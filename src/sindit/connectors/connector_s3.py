from sindit.connectors.connector import Connector
from sindit.connectors.connector_factory import ObjectBuilder, connector_factory
from sindit.knowledge_graph.kg_connector import SINDITKGConnector
from sindit.util import outbound
from sindit.util.log import log_error, logger, node_ref, redact_url
import boto3
from botocore.config import Config
from botocore.exceptions import ClientError
import logging
import threading


def parse_secure(value) -> bool | None:
    """The ``secure`` setting as True, False or None (not set). Accepts
    booleans, 1/0 and "true"/"false"/"1"/"0" in any case; anything else
    raises ValueError rather than quietly meaning "no TLS"."""
    if value is None or (isinstance(value, str) and value.strip() == ""):
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str) and value.strip().lower() in ("true", "1"):
        return True
    if isinstance(value, str) and value.strip().lower() in ("false", "0"):
        return False
    raise ValueError("secure must be true or false")


def _guard_connections(client) -> None:
    """Make a boto3 ``client`` connect only to allowed addresses of its
    endpoint's host (BE-69). botocore's HTTP session makes urllib3 pools
    from one dict of pool classes; changed in place."""
    endpoint = getattr(client, "_endpoint", None)
    if endpoint is None:
        return
    session = endpoint.http_session
    classes = session._pool_classes_by_scheme
    classes.update(outbound.checked_pool_classes(classes))
    session._manager.clear()


class S3Connector(Connector):
    """S3 Object Storage Connector.

    To use S3Connector as standalone class without a running backend;
    * make sure to pass argument "no_update_connection_status"
      to start and stop methods:
        s3.start(no_update_connection_status=True)
        s3.stop(no_update_connection_status=True)

    Parameters:
        host: str: S3 server hostname
        port: int: S3 server port
        access_key_id: str: S3 access key id (required)
        secret_access_key: str: S3 secret access key (required)
        region_name: str: S3 region name (optional)
        secure: bool: Use HTTPS if True, HTTP if False, on any port
            ("true"/"false" and 1/0 are accepted too; anything else raises).
            A host given as an http:// or https:// URL must not contradict
            it. If None, the URL's scheme decides, otherwise HTTPS for 443.
        expiration: int: Expiration time in seconds for the presigned url
        uri: str: URI of the connector (identifier for the connector instance)
    """

    id: str = "s3"

    def __init__(
        self,
        host: str = "localhost",
        port: int = 9000,
        access_key_id: str = None,
        secret_access_key: str = None,
        region_name: str = None,
        secure: bool | None = None,
        expiration: int = 3600,
        uri: str = None,
        kg_connector: SINDITKGConnector = None,
    ):
        super().__init__()
        # No default credentials (BE-38): without them boto3 would use the
        # server's own credential chain, and MinIO's root defaults were used
        # before.
        if not access_key_id or not secret_access_key:
            raise ValueError(
                "An S3 connection needs an access key id (username) and a "
                "secret access key (passwordPath)"
            )
        self.client = None
        self.thread = None
        self._stop_event = threading.Event()
        self.region_name = region_name
        self.kg_connector = kg_connector
        # Convert port to int if it's a string
        if isinstance(port, str):
            try:
                port = int(port) if port else 0
            except ValueError:
                port = 0

        # The configured flag decides, on any port (BE-45); only when it is
        # not set is TLS inferred from the host's scheme or port 443. A flag
        # that contradicts the host's scheme is refused, so neither is
        # silently overridden.
        secure = parse_secure(secure)
        if host.startswith("https://") or host.startswith("http://"):
            scheme_secure = host.startswith("https://")
            if secure is not None and secure != scheme_secure:
                raise ValueError(
                    f"secure is {str(secure).lower()}, but the host is an "
                    f"{'https' if scheme_secure else 'http'}:// URL"
                )
            secure = scheme_secure
        elif secure is None:
            secure = port == 443
        self.secure = secure
        # Construct endpoint URL with proper protocol scheme
        # Check if host already contains protocol
        if host.startswith("http://") or host.startswith("https://"):
            # Host already has protocol, use it as-is
            # Determine default port based on protocol in host
            is_https = host.startswith("https://")
            default_port = 443 if is_https else 80

            if port is None or port == 0 or port == default_port:
                # Omit port if it's default or not specified
                self.endpoint_url = host
            else:
                # Check if port is already in the host
                if f":{port}" in host:
                    self.endpoint_url = host
                else:
                    self.endpoint_url = f"{host}:{port}"
        else:
            # Host doesn't have protocol, add it
            protocol = "https" if secure else "http"
            # Omit port if it's the default port for the protocol or 0/None
            default_port = 443 if secure else 80
            # Set the endpoint_url
            if port is None or port == 0 or port == default_port:
                self.endpoint_url = f"{protocol}://{host}"
            else:
                self.endpoint_url = f"{protocol}://{host}:{port}"
        # Set the s3 connection secrets
        self.__access_key_id = access_key_id
        self.__secret_access_key = secret_access_key
        # Set the URI of this instance of the connector
        if uri is not None:
            self.uri = uri
        else:
            self.uri = f"s3://{host}:{port}"
        # Set the S3 connection expiration time
        if expiration is not None:
            self.expiration = expiration
        else:
            self.expiration = 3600

    def _set_connection_status(self, connected: bool, **kwargs):
        """
        Set the connection status.
        """
        if kwargs.get("no_update_connection_status"):
            logger.debug("no update connection status")
            pass
        else:
            if connected:
                logger.info("connected to s3")
                self.update_connection_status(True)
            else:
                logger.error("could not connect to s3")
                self.update_connection_status(False)

    def start(self, **kwargs):
        """
        Start the S3 client.
        """
        logger.debug("Starting s3 connector client...")
        logger.debug("Endpoint URL: %s", redact_url(self.endpoint_url))
        logger.debug(f"Region: {self.region_name}")
        logger.debug(f"Secure: {self.secure}")
        # A stopped connector can be started again: its URL refresh thread
        # must not see the previous stop (BE-43).
        self._stop_event.clear()
        self.check_destination()

        self.client = boto3.client(
            "s3",
            endpoint_url=self.endpoint_url,
            aws_access_key_id=self.__access_key_id,
            aws_secret_access_key=self.__secret_access_key,
            # SigV4 needs a region; MinIO's default is us-east-1.
            region_name=self.region_name or "us-east-1",
            verify=True,  # SSL certificate verification
            # Without this, presigned URLs fall back to SigV2, which signs the
            # Content-Type: browser uploads that send one fail with
            # SignatureDoesNotMatch. Path-style keeps the bucket in the path,
            # as MinIO behind a single hostname expects.
            # No proxy from the environment: it would resolve the endpoint
            # itself, past the outbound policy (BE-69).
            config=Config(
                signature_version="s3v4",
                s3={"addressing_style": "path"},
                proxies={},
            ),
        )
        _guard_connections(self.client)
        try:
            self.client.list_buckets()
            self._set_connection_status(True, **kwargs)
            self.thread = threading.Thread(
                target=self.update_property, name="connector_s3"
            )
            self.thread.daemon = True
            self.thread.start()
        except Exception as e:
            log_error("S3 connector %s: client not started", e, node_ref(self.uri))
            self._set_connection_status(False, **kwargs)

    def check_destination(self) -> None:
        outbound.check_url(self.endpoint_url)

    def stop(self, **kwargs):
        """
        Stop the S3 client. The refresh thread stops also when closing the
        client fails (B10.1).
        """
        if self.client is not None:
            try:
                self.client.close()
            except Exception as e:
                log_error(
                    "Connector %s could not close its client",
                    e,
                    node_ref(self.uri),
                    level=logging.DEBUG,
                )
        self._set_connection_status(False, **kwargs)
        if self.thread is not None:
            self._stop_event.set()
            self.thread.join()
            self.thread = None
        logger.info(f"S3 connector {node_ref(self.uri)} stopped")

    def list_buckets(self):
        """
        List all buckets in the S3 storage.
        """
        response = self.client.list_buckets()
        return response

    def list_objects(self, bucket: str):
        """
        List all objects in a bucket.
        """
        response = self.client.list_objects_v2(Bucket=bucket)
        return response

    def object_exists(self, bucket: str, key: str) -> bool:
        """
        Whether ``key`` exists in ``bucket``, looked up directly (BE-44).
        False if the object or the bucket does not exist; any other error
        (access denied, the server unreachable) is raised.
        """
        try:
            self.client.head_object(Bucket=bucket, Key=key)
        except ClientError as e:
            code = str(e.response.get("Error", {}).get("Code", ""))
            status = e.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            if status == 404 or code in ("404", "NoSuchKey", "NotFound"):
                return False
            raise
        return True

    def get_object(self, bucket: str, key: str):
        """
        Get information about an object.
        """
        response = self.client.get_object(Bucket=bucket, Key=key)
        return response

    def put_object(self, bucket: str, key: str, data: bytes):
        """Put an object into a bucket.
        The data is the file data to upload.
            :param bucket: string
            :param key: string
            :param data: bytes
        bucket is the name of the bucket to upload the file to.
        The key is the path/filename of the object inside the bucket.
        For example key='random/path/to/file/image.jpg'.
        Example of usage:
        with open('test.jpg', 'rb') as data:
            s3.put_object(bucket='my-bucket', Key='test.jpg', Body=data)
        """
        response = self.client.put_object(Bucket=bucket, Key=key, Body=data)
        return response

    def delete_object(self, bucket: str, key: str):
        """
        Delete an object from a bucket.
        """
        response = self.client.delete_object(Bucket=bucket, Key=key)
        return response

    def create_bucket(self, bucket: str):
        """
        Create a bucket.
        """
        response = self.client.create_bucket(Bucket=bucket)
        return response

    def delete_bucket(self, bucket: str):
        """
        Delete a bucket.
        """
        response = self.client.delete_bucket(Bucket=bucket)
        return response

    def download_object(self, bucket: str, key: str, file_path: str) -> None:
        """Download an object from a bucket.
        bucket is the name of the bucket containing the object.
        key is the name of the object to download.
        file_path is the path in which save the object.
            :param bucket: string
            :param key: string
            :param file_path: string
        """
        self.client.download_file(bucket, key, file_path)

    def create_presigned_url_for_download_object(
        self, bucket: str, key: str, expiration: int = 3600
    ):
        """
        Generate a presigned URL to download an object.

        :param bucket: string
        :param key: string
        :param expiration: Time in seconds for the presigned URL to remain valid

        """
        response = self.client.generate_presigned_url(
            "get_object", Params={"Bucket": bucket, "Key": key}, ExpiresIn=expiration
        )
        return response

    def create_presigned_url_for_upload_object(
        self,
        bucket: str,
        key: str,
        expiration: int = 3600,
        use_post: bool = False,
        fields: dict = None,
        conditions: list = None,
    ):
        """Generate a presigned URL for uploading a file to S3 bucket

        :param bucket: string
        :param key: string
        :param expiration: Time in seconds for the presigned URL to remain valid
        :param use_post: If True, use POST (multipart), if False use PUT (simpler)
        :param fields: Dictionary of prefilled form fields (POST only)
        :param conditions: List of conditions to include in the policy (POST only)
        :return: For PUT: string URL. For POST: Dictionary with 'url' and 'fields'
        :return: None if error.
        """
        try:
            if use_post:
                # Use POST for multipart uploads (more complex)
                response = self.client.generate_presigned_post(
                    bucket,
                    key,
                    Fields=fields,
                    Conditions=conditions,
                    ExpiresIn=expiration,
                )
            else:
                # Use PUT for simple uploads (recommended)
                response = self.client.generate_presigned_url(
                    "put_object",
                    Params={"Bucket": bucket, "Key": key},
                    ExpiresIn=expiration,
                )
        except ClientError as e:
            log_error("S3 connector %s: no upload URL", e, node_ref(self.uri))
            return None

        return response

    def update_property(self):
        """
        Notify all attached properties to update their values.
        """
        while not self._stop_event.is_set():
            try:
                logger.debug(
                    f"S3 Connector node {node_ref(self.uri)} updating property"
                )
                self.notify()
            except Exception as e:
                log_error(
                    "S3 connector %s: error updating its properties",
                    e,
                    node_ref(self.uri),
                )
            self._stop_event.wait(self.expiration)


class S3ConnectorBuilder(ObjectBuilder):
    """
    A class representing an S3 connector builder.
    """

    def build(
        self,
        host: str,
        port: str,
        username: str,
        password: str,
        uri: str,
        kg_connector: SINDITKGConnector = None,
        configuration: dict = None,
        **kwargs,
    ) -> S3Connector:
        region_name = None
        secure = None  # not set: inferred from the port or host
        expiration = 3600
        if configuration is not None:
            if "region_name" in configuration:
                region_name = configuration.get("region_name")
            secure = parse_secure(configuration.get("secure"))
            if "expiration" in configuration:
                try:
                    expiration = int(configuration.get("expiration"))
                except ValueError:
                    pass

        connector = S3Connector(
            host=host,
            port=port,
            access_key_id=username,
            secret_access_key=password,
            region_name=region_name,
            secure=secure,
            expiration=expiration,
            uri=uri,
            kg_connector=kg_connector,
        )
        return connector


connector_factory.register_builder(S3Connector.id, S3ConnectorBuilder())
