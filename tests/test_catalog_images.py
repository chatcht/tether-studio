import tempfile
import unittest
from unittest.mock import patch

from app.image_pipeline.paths import set_root
from app.image_pipeline.storage import get_job, update_job
from app.normalize import clear_batches, drop_unstocked, list_jobs, release_next, repack_waiting, resume_pending, review_batch, submit
from app.products import catalog_images


def _page(nodes, has_next=False):
    return {
        "products": {
            "pageInfo": {"hasNextPage": has_next, "endCursor": "next" if has_next else None},
            "edges": [{"node": node} for node in nodes],
        }
    }


class CatalogImagesTest(unittest.TestCase):
    def test_an_exact_vendor_keeps_every_photo(self):
        node = {
            "id": "gid://shopify/Product/1",
            "title": "Coat",
            "vendor": "Yohji Yamamoto",
            "productType": "Outerwear",
            "media": {
                "nodes": [
                    {"id": "gid://shopify/MediaImage/9", "mediaContentType": "IMAGE", "image": {"url": "https://cdn.shopify.com/s/files/coat-a.jpg"}},
                    {"mediaContentType": "IMAGE", "image": {"url": "https://cdn.shopify.com/s/files/coat-b.jpg?v=1"}},
                    {"mediaContentType": "VIDEO"},
                ]
            },
        }
        with patch("app.products.shopify_graphql", return_value=_page([node])) as fake:
            result = catalog_images("Yohji Yamamoto")
        self.assertEqual(fake.call_args.args[1]["q"], 'vendor:"Yohji Yamamoto" inventory_total:>0')
        self.assertEqual(result["count"], 2)
        self.assertEqual([image["index"] for image in result["images"]], [1, 2])
        self.assertEqual(result["images"][0]["productType"], "Outerwear")
        self.assertEqual(result["images"][0]["mediaId"], "gid://shopify/MediaImage/9")
        self.assertEqual(result["images"][1]["filename"], "coat-b.jpg")

    def test_a_partial_name_skips_other_vendors(self):
        yohji = {
            "id": "gid://shopify/Product/1",
            "title": "Coat",
            "vendor": "Yohji Yamamoto",
            "productType": "",
            "media": {"nodes": [{"mediaContentType": "IMAGE", "image": {"url": "https://cdn.shopify.com/a.jpg"}}]},
        }
        other = {
            "id": "gid://shopify/Product/2",
            "title": "Yohji-style shirt",
            "vendor": "Other",
            "productType": "",
            "media": {"nodes": [{"mediaContentType": "IMAGE", "image": {"url": "https://cdn.shopify.com/b.jpg"}}]},
        }

        def fake(_query, variables=None):
            if str(variables["q"]).startswith("vendor:"):
                return _page([])
            return _page([yohji, other])

        with patch("app.products.shopify_graphql", side_effect=fake):
            result = catalog_images("yohji")
        self.assertEqual([image["vendor"] for image in result["images"]], ["Yohji Yamamoto"])

    def test_a_tag_drops_other_products(self):
        kept = {
            "id": "gid://shopify/Product/1",
            "title": "Coat",
            "vendor": "Eckhaus Latta",
            "productType": "",
            "tags": ["AW26"],
            "media": {"nodes": [{"mediaContentType": "IMAGE", "image": {"url": "https://cdn.shopify.com/a.jpg"}}]},
        }
        other = {
            "id": "gid://shopify/Product/2",
            "title": "Hat",
            "vendor": "Eckhaus Latta",
            "productType": "",
            "tags": ["SS25"],
            "media": {"nodes": [{"mediaContentType": "IMAGE", "image": {"url": "https://cdn.shopify.com/b.jpg"}}]},
        }

        def fake(_query, variables=None):
            self.assertEqual(variables["q"], 'vendor:"Eckhaus Latta" tag:"AW26" inventory_total:>0')
            return _page([kept, other])

        with patch("app.products.shopify_graphql", side_effect=fake):
            result = catalog_images("Eckhaus Latta", "AW26")
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["images"][0]["tags"], ["AW26"])
        self.assertEqual(result["tag"], "AW26")

    def test_a_product_type_drops_other_products(self):
        coat = {
            "id": "gid://shopify/Product/1",
            "title": "Coat",
            "vendor": "Y-3",
            "productType": "Outerwear",
            "tags": ["AW26"],
            "media": {"nodes": [{"mediaContentType": "IMAGE", "image": {"url": "https://cdn.shopify.com/a.jpg"}}]},
        }
        shirt = {
            "id": "gid://shopify/Product/2",
            "title": "Shirt",
            "vendor": "Y-3",
            "productType": "Tops",
            "tags": ["AW26"],
            "media": {"nodes": [{"mediaContentType": "IMAGE", "image": {"url": "https://cdn.shopify.com/b.jpg"}}]},
        }

        def fake(_query, variables=None):
            self.assertEqual(variables["q"], 'vendor:"Y-3" tag:"AW26" product_type:"Outerwear" inventory_total:>0')
            return _page([coat, shirt])

        with patch("app.products.shopify_graphql", side_effect=fake):
            result = catalog_images("Y-3", "AW26", "Outerwear")
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["images"][0]["productType"], "Outerwear")
        self.assertEqual(result["product_type"], "Outerwear")

    def test_out_of_stock_products_are_left_out(self):
        stocked = {
            "id": "gid://shopify/Product/1",
            "title": "Coat",
            "vendor": "Y-3",
            "productType": "Outerwear",
            "totalInventory": 2,
            "media": {"nodes": [{"mediaContentType": "IMAGE", "image": {"url": "https://cdn.shopify.com/a.jpg"}}]},
        }
        sold = {
            "id": "gid://shopify/Product/2",
            "title": "Hat",
            "vendor": "Y-3",
            "productType": "Hats",
            "totalInventory": 0,
            "media": {"nodes": [{"mediaContentType": "IMAGE", "image": {"url": "https://cdn.shopify.com/b.jpg"}}]},
        }
        with patch("app.products.shopify_graphql", return_value=_page([stocked, sold])):
            result = catalog_images("Y-3")
        self.assertEqual([image["title"] for image in result["images"]], ["Coat"])
        self.assertTrue(result["in_stock"])
        with patch("app.products.shopify_graphql", return_value=_page([stocked, sold])):
            everything = catalog_images("Y-3", in_stock=False)
        self.assertEqual(everything["count"], 2)

    def test_one_letter_is_rejected(self):
        with self.assertRaises(ValueError):
            catalog_images("a")


def _png(number: int) -> bytes:
    return b"\x89PNG\r\n\x1a\n" + bytes([number]) + b"batch"


class BatchScheduleTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        set_root(self.tmp.name)

    def tearDown(self):
        set_root(None)
        self.tmp.cleanup()

    def test_the_next_batch_waits_until_this_one_is_reviewed(self):
        result = submit(
            None,
            [(f"{number}.png", _png(number)) for number in range(5)],
            {"batch_size": 2, "tag": "AW26", "vendor": "Eckhaus Latta"},
            start=False,
        )
        jobs = result["jobs"]
        self.assertEqual([job["state"] for job in jobs], ["pending", "pending", "queued", "queued", "queued"])
        self.assertEqual(jobs[0]["tag"], "AW26")
        self.assertEqual(jobs[0]["batch_count"], 3)
        run_id = jobs[0]["run_id"]
        with self.assertRaises(ValueError):
            review_batch(run_id)
        for job in jobs[:2]:
            update_job(job["id"], state="approved", decision="approved")
        review_batch(run_id)
        with patch("app.normalize.start_workers") as workers:
            released = release_next(run_id)
        self.assertEqual(released["started"], 2)
        workers.assert_called_once()
        self.assertEqual(get_job(jobs[2]["id"])["state"], "pending")
        self.assertEqual(get_job(jobs[4]["id"])["state"], "queued")
        self.assertEqual(list_jobs(tag="AW26")["count"], 5)
        self.assertEqual(list_jobs(tag="Other")["count"], 0)
        update_job(jobs[0]["id"], product_type="Outerwear")
        self.assertEqual(list_jobs(product_type="Outerwear")["count"], 1)
        self.assertEqual(list_jobs(product_type="Hats")["count"], 0)
        self.assertIn("Outerwear", list_jobs()["product_types"])
        self.assertFalse(list_jobs()["runs"][0]["reviewed"])

    def test_clear_batches_empties_the_queue_for_a_new_selection(self):
        first = submit(None, [("a.png", _png(1))], {"batch_size": 1}, start=False)
        update_job(first["jobs"][0]["id"], state="processing")
        with self.assertRaises(ValueError):
            clear_batches()
        update_job(first["jobs"][0]["id"], state="queued")
        cleared = clear_batches()
        self.assertEqual(cleared["cleared"], 1)
        self.assertEqual(list_jobs()["count"], 0)
        again = submit(None, [("a.png", _png(1))], {"batch_size": 1}, start=False)
        self.assertEqual(again["jobs"][0]["state"], "pending")
        self.assertNotEqual(again["jobs"][0]["id"], first["jobs"][0]["id"])

    def test_a_restart_picks_up_an_interrupted_photo(self):
        result = submit(None, [("a.png", _png(7))], start=False)
        job_id = result["jobs"][0]["id"]
        update_job(job_id, state="qa_review")
        with patch("app.normalize.start_workers") as workers:
            resume_pending()
        self.assertEqual(get_job(job_id)["state"], "pending")
        workers.assert_called_once()
        self.assertEqual(workers.call_args.args[0], [job_id])

    def test_waiting_photos_for_sold_out_products_are_removed(self):
        result = submit(
            None,
            [(f"{number}.png", _png(number)) for number in range(4)],
            {"batch_size": 2},
            start=False,
        )
        jobs = result["jobs"]
        for job, product_id in zip(jobs, ["gid://shopify/Product/1", "gid://shopify/Product/1", "gid://shopify/Product/2", "gid://shopify/Product/9"]):
            update_job(job["id"], product_id=product_id)
        for job in jobs[:2]:
            update_job(job["id"], state="approved", decision="approved")
        removed = drop_unstocked(lambda _ids: {"gid://shopify/Product/1": 0, "gid://shopify/Product/2": 4, "gid://shopify/Product/9": 0})
        self.assertEqual(removed["removed"], 1)
        self.assertEqual(get_job(jobs[0]["id"])["state"], "approved")
        self.assertEqual(get_job(jobs[2]["id"])["state"], "queued")
        with self.assertRaises(KeyError):
            get_job(jobs[3]["id"])

    def test_waiting_photos_are_packed_back_into_full_batches(self):
        result = submit(
            None,
            [(f"{number}.png", _png(number + 20)) for number in range(8)],
            {"batch_size": 3},
            start=False,
        )
        jobs = result["jobs"]
        run_id = jobs[0]["run_id"]
        for job in jobs[:3]:
            update_job(job["id"], state="approved", decision="approved", batch_reviewed=True)
        from app.image_pipeline.storage import delete_job

        delete_job(jobs[3]["id"])
        delete_job(jobs[4]["id"])
        packed = repack_waiting(run_id)
        self.assertEqual(packed["waiting"], 3)
        self.assertEqual(packed["batch_size"], 3)
        self.assertEqual(get_job(jobs[5]["id"])["batch_number"], 2)
        self.assertEqual(get_job(jobs[7]["id"])["batch_number"], 2)
        self.assertEqual(get_job(jobs[0]["id"])["batch_number"], 1)
        self.assertEqual(get_job(jobs[0]["id"])["batch_count"], 2)


if __name__ == "__main__":
    unittest.main()
