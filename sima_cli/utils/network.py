import requests
from sima_cli.utils import tls

# This module wraps common network calls like GET and HEAD
# to centralize error handling, auth injection, and logging if needed.

def get(url, headers=None, timeout=10):
    """
    Wrapper around a GET under the sima-cli TLS policy, with built-in error checking.
    
    Args:
        url (str): The target URL.
        headers (dict, optional): HTTP headers to include.
        timeout (int): Request timeout in seconds.

    Returns:
        requests.Response: The successful response object.

    Raises:
        HTTPError: If the response contains an HTTP error status.
    """
    response = tls.request("GET", url, headers=headers, timeout=timeout)
    response.raise_for_status()
    return response

def head(url, headers=None, timeout=10):
    """
    Wrapper around a HEAD (redirects not followed) under the sima-cli TLS policy, with built-in error checking.
    
    Args:
        url (str): The target URL.
        headers (dict, optional): HTTP headers to include.
        timeout (int): Request timeout in seconds.

    Returns:
        requests.Response: The successful HEAD response.

    Raises:
        HTTPError: If the response contains an HTTP error status.
    """
    response = tls.request("HEAD", url, headers=headers, timeout=timeout, allow_redirects=False)
    response.raise_for_status()
    return response
