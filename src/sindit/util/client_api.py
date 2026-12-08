import json
import time
from typing import Dict

import requests
from requests.exceptions import RequestException as ReqExc
from urllib3.exceptions import ReadTimeoutError
from sindit.util.log import log_error, logger, redact_url

# FAST_API_HOST = get_environment_variable("FAST_API_HOST")
# FAST_API_PORT = get_environment_variable_int("FAST_API_PORT")
# API_URI = f"http://{FAST_API_HOST}:{FAST_API_PORT}"


# Seconds to wait for a connection and for each answer when a caller passes
# no ``timeout`` (requests waits forever without one, BE-25).
DEFAULT_TIMEOUT = 300


def _timed_out(error: ReqExc) -> bool:
    """Whether ``error`` is a timeout. requests raises a timeout while
    reading the body (after the headers arrived) as a ``ConnectionError``
    wrapping urllib3's ``ReadTimeoutError``."""
    return isinstance(error, requests.Timeout) or (
        isinstance(error, requests.ConnectionError)
        and any(isinstance(arg, ReadTimeoutError) for arg in error.args)
    )


class ClientAPI:
    def __init__(self, api_uri: str, http=None):
        """``http``: what sends the requests, with ``requests``' functions
        (``get``, ``post``, ...); ``requests`` itself by default. A user's
        destination takes ``outbound.checked_requests`` (BE-69)."""
        self.api_uri = api_uri
        self._http = http if http is not None else requests

    def _handle_request_exception(self, retry_number: int = 0):
        logger.info("API not available!")
        logger.info("Tried to connect to %s", redact_url(self.api_uri))

        sleep_time = min(60, 1 * (2**retry_number))

        logger.info(f"Retrying in {sleep_time} seconds...")
        time.sleep(sleep_time)

    def _with_retries(self, send, retries: int, retry_timeouts: bool = True):
        """Call ``send`` (one request) until it returns, at most ``retries``
        times again after the first attempt (negative: without limit),
        sleeping between attempts only. After the last attempt the request
        error is raised, never ``None`` returned (BE-26). With
        ``retry_timeouts`` False a timeout raises ``requests.Timeout`` at
        once."""
        attempt = 0
        while True:
            try:
                return send()
            except ReqExc as e:
                if not retry_timeouts and _timed_out(e):
                    if isinstance(e, requests.Timeout):
                        raise
                    raise requests.ReadTimeout(*e.args, request=e.request) from e
                if 0 <= retries <= attempt:
                    raise
                self._handle_request_exception(attempt)
                attempt += 1

    def get_json(
        self,
        relative_path: str,
        retries: int = -1,
        timeout: int = 30,
        result_class=None,
        **kwargs,
    ):
        """
        Get request to the specified api endpoint
        :param relative_path:
        :param retries: how often to retry if the call failed.
            Negative numbers mean (about) unlimited.
        :return: the response json as dict, or the response if it is not ok
        :raises requests.RequestException: the last attempt's error
        """

        def get_once():
            response = self._http.get(
                self.api_uri + relative_path, timeout=timeout, **kwargs
            )
            if response.ok is False:
                return response

            # Inside the retries, as before: a body that is not JSON raises
            # requests' JSONDecodeError (a RequestException) and is retried.
            resp_dict = response.json()

            if result_class is not None:
                return result_class.from_json(str(resp_dict))
            if isinstance(resp_dict, str):
                # Sometimes, the json is still represented as string
                # instead of dict
                return json.loads(resp_dict)
            return resp_dict

        try:
            return self._with_retries(get_once, retries)
        except ReqExc as e:
            # Not the arguments (headers can hold a key), nor the
            # URL's query or the error's text, which quotes it (BE-31).
            log_error(
                "Failed to execute GET %s",
                e,
                redact_url(self.api_uri + relative_path),
            )
            raise

    def get_raw(self, relative_path: str, retries: int = -1, **kwargs):
        """
        Get request to the specified api endpoint
        :param relative_path:
        :param retries: how often to retry if the call failed.
            Negative numbers mean (about) unlimited.
        :return: Complete response object
        :raises requests.RequestException: the last attempt's error
        """
        return self._with_retries(
            lambda: self._http.get(self.api_uri + relative_path, timeout=300, **kwargs),
            retries,
        )

    def get_str(self, relative_path: str, retries: int = -1, **kwargs):
        """
        Get request to the specified api endpoint
        :param relative_path:
        :return: the response as string, or the response if it is not ok
        :raises requests.RequestException: the last attempt's error
        """
        response = self._with_retries(
            lambda: self._http.get(self.api_uri + relative_path, timeout=30, **kwargs),
            retries,
        )
        return response if response.ok is False else response.text

    def get_int(self, relative_path: str, retries: int = -1, **kwargs):
        """
        Get request to the specified api endpoint
        :param relative_path:
        :param retries: how often to retry if the call failed.
            Negative numbers mean (about) unlimited.
        :return: the response as int number, or the response if it is not ok
        :raises requests.RequestException: the last attempt's error
        """
        response = self._with_retries(
            lambda: self._http.get(self.api_uri + relative_path, timeout=30, **kwargs),
            retries,
        )
        return response if response.ok is False else int(response.text)

    def get_float(self, relative_path: str, retries: int = -1, **kwargs):
        """
        Get request to the specified api endpoint
        :param relative_path:
        :param retries: how often to retry if the call failed.
            Negative numbers mean (about) unlimited.
        :return: the response as float number, or the response if it is not ok
        :raises requests.RequestException: the last attempt's error
        """
        response = self._with_retries(
            lambda: self._http.get(self.api_uri + relative_path, timeout=30, **kwargs),
            retries,
        )
        return response if response.ok is False else float(response.text)

    def patch(self, relative_path: str, retries: int = -1, **kwargs):
        """Patch request. Returns the response object; raises the last
        attempt's ``requests.RequestException``."""
        return self._with_retries(
            lambda: self._http.patch(
                self.api_uri + relative_path,
                **{"timeout": DEFAULT_TIMEOUT, **kwargs},
            ),
            retries,
        )

    def put(
        self,
        relative_path: str,
        data: Dict = None,
        json: Dict = None,
        retries: int = -1,
        **kwargs,
    ):
        """Put request. Returns the response object.

        Args:
        relative_path (str): _description_
        retries: how often to retry if the call failed.
            Negative numbers mean (about) unlimited.
            data (Dict, optional): _description_. Defaults to None.
            json (Dict, optional): _description_. Defaults to None.

        Returns: Complete response object
        Raises: the last attempt's ``requests.RequestException``
        """
        return self._with_retries(
            lambda: self._http.put(
                self.api_uri + relative_path,
                data=data,
                json=json,
                **{"timeout": DEFAULT_TIMEOUT, **kwargs},
            ),
            retries,
        )

    def post(
        self,
        relative_path: str,
        data: Dict = None,
        json: Dict = None,
        retries: int = -1,
        retry_timeouts: bool = True,
        **kwargs,
    ):
        """Post request. Returns the response body text

        Args:
        relative_path (str): _description_
        retries: how often to retry if the call failed.
            Negative numbners mean (about) unlimited.
        retry_timeouts: if False, a request past its timeout raises
            ``requests.Timeout`` instead of being retried.
            data (Dict, optional): _description_. Defaults to None.
            json (Dict, optional): _description_. Defaults to None.

        Returns: Complete response object
        Raises: the last attempt's ``requests.RequestException``
        """
        return self._with_retries(
            lambda: self._http.post(
                self.api_uri + relative_path,
                data=data,
                json=json,
                **{"timeout": DEFAULT_TIMEOUT, **kwargs},
            ),
            retries,
            retry_timeouts=retry_timeouts,
        )

    def delete(self, relative_path: str, retries: int = -1, **kwargs):
        """Delete request. Returns the response body text

        Args:
        relative_path (str): _description_
        retries: how often to retry if the call failed.
            Negative numbners mean (about) unlimited.


        Returns: Complete response object
        Raises: the last attempt's ``requests.RequestException``
        """
        return self._with_retries(
            lambda: self._http.delete(
                self.api_uri + relative_path,
                **{"timeout": DEFAULT_TIMEOUT, **kwargs},
            ),
            retries,
        )
