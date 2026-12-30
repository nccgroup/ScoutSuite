import urllib.parse

from ScoutSuite.core.console import print_debug, print_exception
from ScoutSuite.providers.utils import run_concurrently

# The SDK default is also 60 seconds, it is set explicitly so that it does not depend on the SDK
REQUEST_TIMEOUT_SECONDS = 60

# Safety net: a (buggy) API that keeps returning a next page must not make the scan run forever
MAX_PAGES = 1000

PAGE_SIZE = 100

ACCESS_DENIED_STATUSES = (401, 403)


class IBMPaginationError(Exception):
    pass


class IBMUnexpectedResponseError(Exception):
    pass


class IBMIncompleteListError(Exception):
    pass


def get_query_param(link, name):
    """
    Returns the value of a query parameter of a link, None if there is no link. A link without the parameter is an
    error: ignoring it would silently drop the next pages.
    """
    if not link:
        return None
    values = urllib.parse.parse_qs(urllib.parse.urlparse(link).query).get(name)
    if not values:
        raise IBMPaginationError(f'The link to the next page has no "{name}" parameter')
    return values[0]


class IBMServiceFacade:
    """
    What the facades of the IBM Cloud services have in common: every list method follows all the pages, and a call that
    fails (for example because the identity running Scout lacks the access) is logged once, remembered in 'errors' and
    does not stop the scan: the data it would have returned is missing, so it must never be reported as a passed check.
    'errors' is copied to the report by the resources of the service.
    """

    # Used in the log messages
    service_label = ''

    def __init__(self):
        self.errors = {}

    def _record_error(self, collection, exception, partial=False):
        """
        Remembers that a call failed, and logs it the first time. It must be called after the 'except' block, not in
        it: the log would then include the traceback, which contains the message of the exception. The type of the
        exception and the HTTP status are enough, and the message is not known to be free of secrets.
        """
        status = getattr(exception, 'status_code', None)
        if collection in self.errors:
            self.errors[collection]['failures'] += 1
            self.errors[collection]['partial'] = self.errors[collection]['partial'] or partial
            print_debug(f'Failed again to retrieve {self.service_label} {collection}: '
                        f'{type(exception).__name__}, HTTP {status}')
            return
        reason = 'access_denied' if status in ACCESS_DENIED_STATUSES else 'error'
        self.errors[collection] = {'reason': reason, 'http_status': status, 'failures': 1, 'partial': partial}
        print_exception(f'Failed to retrieve {self.service_label} {collection} ({reason}, {type(exception).__name__}, '
                        f'HTTP {status}){": the data is incomplete" if partial else ""}')

    def record_unexpected_response(self, collection):
        """
        Records that the answer of a call is not usable: it does not have the data that Scout needs.
        """
        self._record_error(collection, IBMUnexpectedResponseError())

    async def _list_all(self, collection, request, items_key, next_token):
        """
        Follows all the pages of a list call.

        :param collection:  name used to report a failure
        :param request:     function that takes the token of the page (None for the first one) and returns the result
        :param items_key:   key of the items in a page
        :param next_token:  function that takes a page and returns the token of the next one (None for the last one)
        :return:            the items. If a call fails, the items of the previous pages (none if it is the first)
        """
        items = []
        token = None
        seen_tokens = set()
        pages_read = 0
        try:
            for _ in range(MAX_PAGES):
                page = await run_concurrently(lambda token=token: request(token))
                pages_read += 1
                items.extend(page.get(items_key) or [])
                token = next_token(page)
                if token is None:
                    return items
                if token in seen_tokens:
                    raise IBMPaginationError('The next page is a page that was already received')
                seen_tokens.add(token)
            raise IBMPaginationError(f'More than {MAX_PAGES} pages')
        except Exception as e:
            error = e
        self._record_error(collection, error, partial=pages_read > 0)
        return items

    async def _get(self, collection, request):
        try:
            return await run_concurrently(request)
        except Exception as e:
            error = e
        self._record_error(collection, error)
        return None

    async def _get_result(self, collection, request, required_keys):
        """
        Returns the result of a call that returns one object. A result that lacks all the keys that Scout needs is an
        error: it would otherwise be seen as a setting that has no value, and not as missing data.
        """
        response = await self._get(collection, request)
        if response is None:
            return None
        result = response.get_result()
        if not isinstance(result, dict) or not any(result.get(key) is not None for key in required_keys):
            self.record_unexpected_response(collection)
            return None
        return result
