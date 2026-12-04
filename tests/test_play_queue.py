import asyncio
import unittest

from dotmap import DotMap

import plex.adapters as pa  # noqa: F401
from plex.play_queue import PlayQueue


def item(i):
    return DotMap(playQueueItemID=1000 + i, key=f"/library/metadata/{i}")


class PagedQueue(PlayQueue):
    """A play queue whose first page covers offsets first..last of total."""

    def __init__(self, total, first, last, selected, serves_more=True):
        super().__init__("/playQueues/1?own=1", None)
        self.all = [item(i) for i in range(total)]
        self.serves_more = serves_more
        self.fetches = 0
        self.info = DotMap(playQueueID=1, playQueueTotalCount=total, playQueueSelectedItemOffset=selected,
                           playQueueSelectedItemID=1000 + selected, Metadata=self.all[first:last + 1])
        self.start_offset = first

    async def more(self, after=True):
        self.fetches += 1
        if not self.serves_more:
            return
        if after:
            new = self.all[self.last_offset + 1:self.last_offset + 21]
            self.info.Metadata += new
        else:
            new = self.all[max(0, self.start_offset - 20):self.start_offset]
            self.info.Metadata = new + self.info.Metadata
            self.start_offset -= len(new)


class PagingTest(unittest.TestCase):
    """Observed live 2026-12-04: a queue of 33 whose first page held offsets
    1 to 32. Selecting a track recursed until Python gave up, so the
    player's track change was never followed and controllers showed the
    wrong song."""

    def test_the_last_item_before_the_page_is_fetched(self):
        q = PagedQueue(total=33, first=1, last=32, selected=21)
        asyncio.run(q.set_selected_offset(22))
        self.assertEqual(q.start_offset, 0)
        self.assertEqual(q.info.playQueueSelectedItemID, 1022)

    def test_a_server_with_nothing_more_does_not_loop(self):
        q = PagedQueue(total=33, first=1, last=32, selected=21, serves_more=False)
        asyncio.run(q.set_selected_offset(22))
        self.assertEqual(q.info.playQueueSelectedItemID, 1022)
        self.assertLessEqual(q.fetches, 2)

    def test_a_track_beyond_what_the_server_gives_is_an_error_not_a_loop(self):
        q = PagedQueue(total=33, first=1, last=32, selected=21, serves_more=False)
        with self.assertRaises(IndexError):
            asyncio.run(q.track(0))

    def test_tracks_further_along_are_fetched(self):
        q = PagedQueue(total=200, first=0, last=49, selected=10)
        self.assertEqual(asyncio.run(q.track(120)).playQueueItemID, 1120)


class BriefErrorTest(unittest.TestCase):
    """Observed live 2026-12-04: a failed resume logged the queue URL with
    its Plex token."""

    def test_tokens_never_reach_the_log(self):
        from utils import brief_error
        e = RuntimeError("GET https://pms:32400/playQueues/5?own=1&X-Plex-Token=transient-secret failed")
        self.assertNotIn("secret", brief_error(e))

    def test_a_failed_request_is_described_by_status_and_path(self):
        import aiohttp
        from yarl import URL
        from utils import brief_error
        info = aiohttp.RequestInfo(URL("https://pms:32400/playQueues/5?X-Plex-Token=secret"), "GET", {},
                                   URL("https://pms:32400/playQueues/5?X-Plex-Token=secret"))
        e = aiohttp.ClientResponseError(info, (), status=404, message="Not Found")
        self.assertEqual(brief_error(e), "HTTP 404 Not Found for /playQueues/5")


if __name__ == "__main__":
    unittest.main()
