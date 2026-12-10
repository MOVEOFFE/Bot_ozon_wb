import unittest

from http_client import close_http_session, get_http_session, http_session


class HttpClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_http_session_reuses_single_session_and_closes_cleanly(self):
        s1 = get_http_session()
        s2 = get_http_session()
        self.assertIs(s1, s2)
        self.assertFalse(s1.closed)

        async with http_session() as s3:
            self.assertIs(s3, s1)
        self.assertFalse(s1.closed)

        await close_http_session()
        self.assertTrue(s1.closed)

        s4 = get_http_session()
        self.assertIsNot(s4, s1)
        self.assertFalse(s4.closed)
        await close_http_session()
