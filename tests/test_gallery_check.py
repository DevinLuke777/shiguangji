import copy
import unittest

from gallery_check import (
    GalleryCheckResult,
    STATUS_COMPLETE,
    STATUS_MISSING,
    STATUS_UNVERIFIABLE,
    check_gallery_completeness,
)


def _make_image_list(count):
    return [
        {"urlDefault": f"https://sns-webpic-qc.xhscdn.com/img_{idx}.jpg"}
        for idx in range(1, count + 1)
    ]


class TestCheckGalleryCompleteness(unittest.TestCase):
    def test_51_images_complete_list_reversed_set_and_generator(self):
        image_list = _make_image_list(51)
        for downloaded in (
            list(range(1, 52)),
            list(range(51, 0, -1)),
            set(range(1, 52)),
            (i for i in range(1, 52)),
        ):
            result = check_gallery_completeness(image_list, downloaded)
            self.assertIsInstance(result, GalleryCheckResult)
            self.assertEqual(result.status, STATUS_COMPLETE)
            self.assertTrue(result.is_complete)
            self.assertEqual(result.expected_count, 51)
            self.assertEqual(result.missing_indices, ())
            self.assertEqual(result.duplicate_indices, ())
            self.assertEqual(result.extra_indices, ())
            self.assertEqual(result.invalid_source_indices, ())
            self.assertEqual(result.invalid_downloaded_indices, ())

    def test_51_images_truncated_to_20_is_missing(self):
        image_list = _make_image_list(51)
        result = check_gallery_completeness(image_list, list(range(1, 21)))
        self.assertEqual(result.status, STATUS_MISSING)
        self.assertFalse(result.is_complete)
        self.assertEqual(result.expected_count, 51)
        self.assertEqual(result.missing_indices, tuple(range(21, 52)))
        self.assertEqual(result.duplicate_indices, ())
        self.assertEqual(result.extra_indices, ())

    def test_51_images_missing_single_index_beyond_20(self):
        image_list = _make_image_list(51)
        downloaded = [i for i in range(1, 52) if i != 37]
        result = check_gallery_completeness(image_list, downloaded)
        self.assertEqual(result.status, STATUS_MISSING)
        self.assertFalse(result.is_complete)
        self.assertEqual(result.expected_count, 51)
        self.assertEqual(result.missing_indices, (37,))

    def test_valid_xhs_image_entry_variants(self):
        image_list = [
            {"urlDefault": "https://sns-webpic-qc.xhscdn.com/1.jpg"},
            {"urlPre": "http://sns-webpic-qc.xhscdn.com/2.jpg"},
            {"url": "//ci.xiaohongshu.com/3.png"},
            {"infoList": [{"imageScene": "WB_DFT", "url": "https://sns-webpic-qc.xhscdn.com/4.jpg"}]},
            {"fileId": "1040g00831abc123"},
            {"urlDefault": "https:\\/\\/sns-webpic-qc.xhscdn.com\\/6.jpg"},
            {"urlDefault": "https://sns-webpic-qc.xhscdn.com/7.jpg", "livePhoto": True},
        ]
        result = check_gallery_completeness(image_list, list(range(1, 8)))
        self.assertEqual(result.status, STATUS_COMPLETE)
        self.assertTrue(result.is_complete)
        self.assertEqual(result.expected_count, 7)

    def test_partial_missing_images(self):
        image_list = _make_image_list(5)
        result = check_gallery_completeness(image_list, [1, 2, 4, 5])
        self.assertEqual(result.status, STATUS_MISSING)
        self.assertFalse(result.is_complete)
        self.assertEqual(result.expected_count, 5)
        self.assertEqual(result.missing_indices, (3,))
        self.assertEqual(result.duplicate_indices, ())
        self.assertEqual(result.extra_indices, ())

    def test_all_missing_images(self):
        image_list = _make_image_list(3)
        result = check_gallery_completeness(image_list, [])
        self.assertEqual(result.status, STATUS_MISSING)
        self.assertFalse(result.is_complete)
        self.assertEqual(result.expected_count, 3)
        self.assertEqual(result.missing_indices, (1, 2, 3))

    def test_duplicate_index_with_matching_length_is_not_complete(self):
        image_list = _make_image_list(3)
        result = check_gallery_completeness(image_list, [1, 2, 2])
        self.assertEqual(result.status, STATUS_UNVERIFIABLE)
        self.assertFalse(result.is_complete)
        self.assertEqual(result.expected_count, 3)
        self.assertEqual(result.duplicate_indices, (2,))
        self.assertEqual(result.missing_indices, (3,))

    def test_duplicate_index_covering_all_indices_is_not_complete(self):
        image_list = _make_image_list(3)
        result = check_gallery_completeness(image_list, [1, 2, 2, 3])
        self.assertEqual(result.status, STATUS_UNVERIFIABLE)
        self.assertFalse(result.is_complete)
        self.assertEqual(result.expected_count, 3)
        self.assertEqual(result.duplicate_indices, (2,))
        self.assertEqual(result.missing_indices, ())

    def test_empty_source_is_unverifiable(self):
        for downloaded in ([], [1]):
            result = check_gallery_completeness([], downloaded)
            self.assertEqual(result.status, STATUS_UNVERIFIABLE)
            self.assertFalse(result.is_complete)
            self.assertIsNone(result.expected_count)

    def test_none_or_non_sequence_source_is_unverifiable(self):
        for bad_source in (
            None,
            {},
            {"urlDefault": "https://sns-webpic-qc.xhscdn.com/1.jpg"},
            "https://sns-webpic-qc.xhscdn.com/1.jpg",
            123,
            {1, 2},
        ):
            result = check_gallery_completeness(bad_source, [1])
            self.assertEqual(result.status, STATUS_UNVERIFIABLE)
            self.assertFalse(result.is_complete)
            self.assertIsNone(result.expected_count)

    def test_illegal_source_entry_is_never_silently_ignored(self):
        image_list = [
            {"urlDefault": "https://sns-webpic-qc.xhscdn.com/1.jpg"},
            None,
            {"urlDefault": "https://sns-webpic-qc.xhscdn.com/3.jpg"},
        ]
        for downloaded in ([1, 2], [1, 2, 3]):
            result = check_gallery_completeness(image_list, downloaded)
            self.assertEqual(result.status, STATUS_UNVERIFIABLE)
            self.assertFalse(result.is_complete)
            self.assertIsNone(result.expected_count)
            self.assertEqual(result.invalid_source_indices, (2,))

    def test_illegal_source_entry_variants(self):
        illegal_entries = [
            None,
            "https://sns-webpic-qc.xhscdn.com/raw-string.jpg",
            123,
            [],
            {},
            {"width": 1080, "height": 1440},
            {"urlDefault": ""},
            {"urlDefault": "   "},
            {"urlDefault": "not-a-url"},
            {"urlDefault": "https://"},
            {"urlDefault": "https:///"},
            {"urlDefault": "https://example.com/has space.jpg"},
            {"urlDefault": 12345},
            {"fileId": ""},
            {"fileId": "   "},
            {"fileId": "bad id"},
            {"fileId": "../escape"},
            {"infoList": []},
            {"infoList": "not-a-list"},
            {"infoList": [{"imageScene": "WB_DFT", "url": ""}]},
            {"livePhoto": True, "stream": {"h264": [{"masterUrl": "https://v.example.com/a.mp4"}]}},
        ]
        valid = {"urlDefault": "https://sns-webpic-qc.xhscdn.com/ok.jpg"}
        for bad in illegal_entries:
            result = check_gallery_completeness([valid, bad], [1, 2])
            self.assertEqual(result.status, STATUS_UNVERIFIABLE, f"expected unverifiable for {bad!r}")
            self.assertFalse(result.is_complete)
            self.assertIsNone(result.expected_count)
            self.assertEqual(result.invalid_source_indices, (2,))

    def test_multiple_illegal_source_entries_all_reported(self):
        valid = {"urlDefault": "https://sns-webpic-qc.xhscdn.com/ok.jpg"}
        image_list = [valid, {}, valid, None, {"urlDefault": ""}]
        result = check_gallery_completeness(image_list, [1, 2, 3, 4, 5])
        self.assertEqual(result.status, STATUS_UNVERIFIABLE)
        self.assertFalse(result.is_complete)
        self.assertIsNone(result.expected_count)
        self.assertEqual(result.invalid_source_indices, (2, 4, 5))

    def test_extra_out_of_range_downloaded_index_is_unverifiable(self):
        image_list = _make_image_list(3)
        result = check_gallery_completeness(image_list, [1, 2, 3, 4])
        self.assertEqual(result.status, STATUS_UNVERIFIABLE)
        self.assertFalse(result.is_complete)
        self.assertEqual(result.expected_count, 3)
        self.assertEqual(result.extra_indices, (4,))
        self.assertEqual(result.missing_indices, ())

    def test_zero_negative_bool_and_non_int_downloaded_indices(self):
        image_list = _make_image_list(3)

        r_zero = check_gallery_completeness(image_list, [0, 1, 2])
        self.assertEqual(r_zero.status, STATUS_UNVERIFIABLE)
        self.assertFalse(r_zero.is_complete)
        self.assertEqual(r_zero.invalid_downloaded_indices, (0,))
        self.assertEqual(r_zero.missing_indices, (3,))

        r_neg = check_gallery_completeness(image_list, [-1, 1, 2])
        self.assertEqual(r_neg.status, STATUS_UNVERIFIABLE)
        self.assertEqual(r_neg.invalid_downloaded_indices, (-1,))
        self.assertEqual(r_neg.missing_indices, (3,))

        r_bool = check_gallery_completeness(image_list, [True, 2, 3])
        self.assertEqual(r_bool.status, STATUS_UNVERIFIABLE)
        self.assertEqual(r_bool.invalid_downloaded_indices, (True,))
        self.assertEqual(r_bool.missing_indices, (1,))

        r_str = check_gallery_completeness(image_list, ["1", "2", "3"])
        self.assertEqual(r_str.status, STATUS_UNVERIFIABLE)
        self.assertEqual(r_str.invalid_downloaded_indices, ("1", "2", "3"))
        self.assertEqual(r_str.missing_indices, (1, 2, 3))

        r_unhashable = check_gallery_completeness(image_list, [[1], 2, 3])
        self.assertEqual(r_unhashable.status, STATUS_UNVERIFIABLE)
        self.assertEqual(r_unhashable.invalid_downloaded_indices, ([1],))
        self.assertEqual(r_unhashable.missing_indices, (1,))

    def test_invalid_downloaded_container_is_unverifiable(self):
        image_list = _make_image_list(2)
        for bad_downloaded in (None, "12", b"12", {1: "a", 2: "b"}, 12):
            result = check_gallery_completeness(image_list, bad_downloaded)
            self.assertEqual(result.status, STATUS_UNVERIFIABLE)
            self.assertFalse(result.is_complete)
            self.assertEqual(result.expected_count, 2)

    def test_pure_function_no_mutation_and_immutable_result(self):
        image_list = _make_image_list(4)
        downloaded = [4, 2, 1, 3]
        orig_images = copy.deepcopy(image_list)
        orig_downloaded = list(downloaded)

        first = check_gallery_completeness(image_list, downloaded)
        second = check_gallery_completeness(image_list, downloaded)

        self.assertEqual(image_list, orig_images)
        self.assertEqual(downloaded, orig_downloaded)
        self.assertEqual(first, second)
        with self.assertRaises(AttributeError):
            first.status = STATUS_MISSING


if __name__ == "__main__":
    unittest.main()
