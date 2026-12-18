from sindit.connectors.connector import Property
from sindit.connectors.connector_factory import ObjectBuilder
from sindit.connectors.connector_factory import property_factory
from sindit.common.semantic_knowledge_graph.rdf_model import URIRefNode
from sindit.knowledge_graph.graph_model import S3ObjectProperty
from sindit.knowledge_graph.kg_connector import SINDITKGConnector
from sindit.connectors.connector_s3 import S3Connector
from sindit.util.datetime_util import get_current_local_time
from sindit.util.log import error_summary, log_error, logger, node_ref
import threading


# Shared upload polling mechanism
class S3UploadPoller:
    """
    Singleton class to poll for S3 uploads across all S3 properties.
    Uses a single thread to check all properties waiting for uploads.
    """

    _instance = None
    _lock = threading.Lock()

    def __new__(cls):
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = super().__new__(cls)
                    cls._instance._initialized = False
        return cls._instance

    def __init__(self):
        if self._initialized:
            return
        self._initialized = True
        self._properties = {}  # {(workspace graph, uri): S3Property}
        self._thread = None
        self._stop_event = threading.Event()
        self._poll_interval = 10  # seconds

    def register(self, property_obj):
        """Register a property for upload polling."""
        with self._lock:
            self._properties[_poll_key(property_obj)] = property_obj
            # A worker told to stop may still be finishing a check and would
            # then exit without seeing this property: start a new one.
            if (
                self._thread is None
                or not self._thread.is_alive()
                or self._stop_event.is_set()
            ):
                self._start_polling()

    def unregister(self, property_obj):
        """Unregister a property from upload polling.

        Only removes ``property_obj`` itself: a replacement registered
        under the same URI stays registered (BE-46).
        """
        with self._lock:
            key = _poll_key(property_obj)
            if self._properties.get(key) is property_obj:
                del self._properties[key]
            # Stop the worker if no properties to monitor
            if not self._properties:
                self._stop_event.set()

    def unregister_workspace(self, graph_uri: str) -> None:
        """Stop polling for every property of workspace ``graph_uri`` (its
        delete, B10.1). Its properties are cleaned up when their connection
        stops; this also covers one left registered, which then writes no
        URL any more."""
        with self._lock:
            left = [p for key, p in self._properties.items() if key[0] == graph_uri]
        for prop in left:
            prop.cleanup()  # unregisters it

    def _start_polling(self):
        """Start a polling worker with its own stop event (lock held).

        A worker that was told to stop keeps its own, set event, so it exits
        after its current check while the new worker goes on.
        """
        self._stop_event = threading.Event()
        self._thread = threading.Thread(
            target=self._poll_loop,
            args=(self._stop_event,),
            name="s3_upload_poller",
            daemon=True,
        )
        self._thread.start()
        logger.info("Started shared S3 upload polling thread")

    def _poll_loop(self, stop_event: threading.Event):
        """Main polling loop."""
        while not stop_event.is_set():
            self._check_uploads()
            stop_event.wait(self._poll_interval)

    def _check_uploads(self):
        """Check all registered properties for upload completion."""
        with self._lock:
            properties_to_check = list(self._properties.values())

        if properties_to_check:
            logger.debug(
                f"Polling {len(properties_to_check)} S3 properties "
                f"for upload completion"
            )

        for prop in properties_to_check:
            try:
                if prop.connector is None:
                    continue

                logger.debug(f"Checking upload status for {node_ref(prop.uri)}")

                if prop._key_exists(prop.connector):
                    logger.info(
                        f"Upload detected for {node_ref(prop.uri)}, "
                        f"switching to download mode"
                    )
                    # Writes nothing if the property was replaced or
                    # removed meanwhile (see S3Property.cleanup).
                    prop._generate_download_url(prop.connector)
                    prop.create_download_url = False
                    self.unregister(prop)
            except Exception as e:
                logger.error(
                    "Error checking upload for %s: %s",
                    node_ref(prop.uri),
                    error_summary(e),
                )


def _poll_key(property_obj) -> tuple:
    """Properties with the same URI in two workspaces are polled apart
    (BE-12)."""
    kg = getattr(property_obj, "kg_connector", None)
    return (kg.get_graph_uri() if kg is not None else None, property_obj.uri)


# Global poller instance
_upload_poller = S3UploadPoller()


class S3Property(Property):
    """
    S3 Property class to manage S3 object storage properties.

    Parameters:
        param: uri: str: URI of the property
        param: bucket: str: S3 bucket name
        param: key: str: S3 object key
        param: expiration: int: Expiration time in seconds for the presigned url
        param: kg_connector: SINDITKGConnector: Knowledge Graph connector
    """

    def __init__(
        self,
        uri: str,
        bucket: str,
        key: str,
        expiration: int = None,
        kg_connector: SINDITKGConnector = None,
    ):
        self.uri = str(uri)
        self.bucket = str(bucket)
        self.key = str(key)
        self.timestamp = None
        self.value = None
        self.kg_connector = kg_connector
        self.create_download_url = None
        # Set by cleanup: a detached property no longer writes its URL to
        # the knowledge graph, so it cannot overwrite its replacement's.
        self._retired = False
        self._publish_lock = threading.Lock()
        if expiration is not None:
            self.expiration = expiration
        else:
            self.expiration = 3600

    def cleanup(self):
        """
        Cleanup resources when the property is detached (re-saved, refreshed,
        moved to another connection or deleted): stop polling for an upload.

        The stored S3 object is never deleted: the property only refers to
        it, and the knowledge graph may still do so (BE-17).
        """
        logger.debug(f"Cleaning up S3 property {node_ref(self.uri)}")
        # Waits for a URL being written (by the upload poller) to finish;
        # after this the property writes nothing more.
        with self._publish_lock:
            self._retired = True
            self.create_download_url = False
        _upload_poller.unregister(self)

    def _bucket_exists(self, connector: S3Connector) -> bool:
        """
        Check if the bucket exists in the S3 storage
        """
        if self.connector is not None:
            s3_connector: S3Connector = connector
            response = s3_connector.list_buckets()
            buckets = response["Buckets"]
            if len(buckets) > 0:
                if self.bucket in [x["Name"] for x in buckets]:
                    return True
                else:
                    return False
            else:
                return False

    def _key_exists(self, connector: S3Connector) -> bool:
        """
        Check if the key/object exists in the S3 storage: a lookup of the
        key itself, whatever the size of the bucket (BE-44). An error other
        than "not found" is raised, so the property is not offered for an
        upload over an object that may exist.
        """
        if self.connector is not None:
            s3_connector: S3Connector = connector
            return s3_connector.object_exists(bucket=self.bucket, key=self.key)
        return False

    def attach(self, connector: S3Connector) -> None:
        """
        Attach the property to S3Connector
        """
        # use the update_value method to set the value and timestamp
        if connector is not None:
            # This will overwrite the expiration with the connector expiration!
            self.expiration = connector.expiration

        logger.debug(
            f"""Attaching S3 property {node_ref(self.uri)} to
            S3 connector {node_ref(connector.uri)}"""
        )
        self.update_value(connector)

    def _publish(self, value, mode: str) -> None:
        """
        Store a presigned URL, its timestamp and the URL mode ("upload" or
        "download") on the property node.

        Only these three fields are written, and only if the stored node
        still has this property's bucket, key and connection: a URL never
        lands on a node that was re-saved meanwhile with another object or
        connection, and never restores older values of other fields.
        """
        self.value = value
        self.timestamp = get_current_local_time()
        if self.kg_connector is None or self.connector is None:
            return
        node = S3ObjectProperty(
            uri=self.uri,
            bucket=self.bucket,
            key=self.key,
            propertyConnection=URIRefNode(uri=str(self.connector.uri)),
            propertyValue=value,
            propertyValueTimestamp=self.timestamp,
            urlMode=mode,
        )
        try:
            self.kg_connector.update_node_if_matches(
                node,
                update_keys=["propertyValue", "propertyValueTimestamp", "urlMode"],
                match_keys=["bucket", "key", "propertyConnection"],
            )
            logger.debug(f"Stored {mode} URL for {node_ref(self.uri)}")
        except Exception as e:
            # The text can quote the URL (BE-31).
            log_error("Failed to store the %s URL for %s", e, mode, node_ref(self.uri))

    def _generate_upload_url(self, connector: S3Connector) -> None:
        """
        Generate a presigned upload URL.
        Uses PUT method which is simpler than POST (no form fields policy issues).
        """
        with self._publish_lock:
            if self._retired:
                return
            logger.debug(f"Creating presigned upload URL for {node_ref(self.uri)}")

            # Use PUT method (use_post=False) for simpler uploads
            url = connector.create_presigned_url_for_upload_object(
                bucket=self.bucket,
                key=self.key,
                expiration=self.expiration,
                use_post=False,  # Use PUT instead of POST
            )
            self._publish(url, "upload")

    def _generate_download_url(self, connector: S3Connector) -> None:
        """
        Generate a presigned download URL.
        """
        with self._publish_lock:
            if self._retired:
                return
            logger.debug(f"Creating presigned download URL for {node_ref(self.uri)}")
            url = connector.create_presigned_url_for_download_object(
                bucket=self.bucket, key=self.key, expiration=self.expiration
            )
            self._publish(url, "download")

    def update_value(self, connector: S3Connector, **kwargs) -> None:
        """
        Update the property value and timestamp.

        This method is called periodically by the connector's notify().
        It generates fresh presigned URLs when needed.

        1) Checks if the bucket exists, if not creates it
        2) If key doesn't exist: generates upload URL and starts polling thread
        3) If key exists: generates download URL
        """
        logger.debug(f"Updating S3 property value {node_ref(self.uri)}")
        if self._retired:
            return
        if self.connector is None:
            logger.error("No connector attached to the property")
            return

        s3_connector: S3Connector = connector

        # Check if client is ready (connector might still be starting)
        if not hasattr(s3_connector, "client") or s3_connector.client is None:
            logger.warning(
                f"S3 connector {node_ref(s3_connector.uri)} not ready yet, "
                f"skipping property update for {node_ref(self.uri)}"
            )
            return

        # Ensure bucket exists
        if not self._bucket_exists(s3_connector):
            logger.debug(
                f"Bucket does not exist, creating bucket for {node_ref(self.uri)}"
            )
            s3_connector.create_bucket(self.bucket)

        # Check if file exists. If that cannot be told, nothing changes: no
        # upload URL for an object that may exist; the connector's next
        # refresh tries again.
        try:
            exists = self._key_exists(s3_connector)
        except Exception as e:
            logger.error(
                f"Could not check whether the object of {node_ref(self.uri)} exists: "
                f"{error_summary(e)}"
            )
            return
        if not exists:
            # File not uploaded yet - generate upload URL
            logger.debug(
                f"Key does not exist, generating upload URL for {node_ref(self.uri)}"
            )
            self._generate_upload_url(s3_connector)

            # Register with shared poller if not already registered
            if self.create_download_url is None:
                self.create_download_url = True
                _upload_poller.register(self)
                logger.debug(
                    f"Registered {node_ref(self.uri)} with shared upload poller"
                )
        else:
            # File exists - generate download URL
            logger.debug(
                f"Key exists, generating download URL for {node_ref(self.uri)}"
            )
            self._generate_download_url(s3_connector)

            # Unregister from poller if registered
            if self.create_download_url:
                _upload_poller.unregister(self)
                self.create_download_url = False
                logger.debug(f"Unregistered {node_ref(self.uri)} from upload poller")


class S3PropertyBuilder(ObjectBuilder):
    def build(self, uri, kg_connector, node, **kwargs) -> S3Property:
        if isinstance(node, S3ObjectProperty):
            bucket = node.bucket
            key = node.key

            new_property = S3Property(
                uri=uri,
                bucket=bucket,
                key=key,
                kg_connector=kg_connector,
            )
            return new_property
        else:
            logger.error(
                f"Node {node_ref(uri)} is not a S3ObjectProperty, "
                f"cannot create S3Property"
            )
            return None


property_factory.register_builder(S3Connector.id, S3PropertyBuilder())
