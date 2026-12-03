import unittest

from fastapi.testclient import TestClient

from financedb.public_api import personal_openapi
from financedb.public_site import create_public_site


WEBSITE = "https://www.example.test"
DOCS = "https://docs.example.test"
API = "https://api.example.test"
CLIENT_DOWNLOAD = "/downloads/financedb_client.py"


class PublicSiteTest(unittest.TestCase):
    def app(self, role):
        return create_public_site(role, website_url=WEBSITE, docs_url=DOCS, api_url=API,
                                  openapi=personal_openapi(API))

    def test_website_only_serves_presentation_and_allowlisted_assets(self):
        with TestClient(self.app("website"), base_url=WEBSITE) as browser:
            homepage = browser.get("/")
            self.assertEqual(homepage.status_code, 200)
            self.assertIn("金融数据库", homepage.text)
            self.assertIn(DOCS, homepage.text)
            self.assertIn(f'href="{CLIENT_DOWNLOAD}" download>下载签名客户端', homepage.text)
            self.assertIn("connect-src 'none'", homepage.headers["Content-Security-Policy"])
            download = browser.get(CLIENT_DOWNLOAD)
            self.assertEqual(download.status_code, 200)
            self.assertEqual(download.headers["Content-Disposition"], 'attachment; filename="financedb_client.py"')
            self.assertIn("def sign_headers(", download.text)
            for asset in ("public.css", "public.js"):
                self.assertEqual(browser.get(f"/assets/{asset}").status_code, 200, asset)
            for path in ("/assets/key.json", "/downloads/key.json", "/openapi.json", "/v1/datasets", "/account/api-key"):
                self.assertEqual(browser.get(path).status_code, 404, path)

    def test_docs_only_describe_schema_and_synthetic_examples(self):
        with TestClient(self.app("docs"), base_url=DOCS) as browser:
            index = browser.get("/")
            self.assertEqual(index.status_code, 200)
            self.assertIn("Signature-Input", index.text)
            self.assertIn(f'href="{CLIENT_DOWNLOAD}"', index.text)
            self.assertIn(".venv/bin/python financedb_client.py --key-file", index.text)
            self.assertNotIn("python -m financedb", index.text)
            download = browser.get(CLIENT_DOWNLOAD)
            self.assertEqual(download.status_code, 200)
            self.assertEqual(download.headers["Content-Disposition"], 'attachment; filename="financedb_client.py"')
            self.assertIn("def sign_headers(", download.text)
            self.assertIn("/datasets/daily", index.text)
            self.assertIn("/datasets/fund_nav", index.text)
            daily = browser.get("/datasets/daily")
            self.assertEqual(daily.status_code, 200)
            self.assertIn("/v1/datasets/daily/rows", daily.text)
            self.assertIn("合成响应示例", daily.text)
            self.assertIn(".venv/bin/python financedb_client.py --key-file", daily.text)
            self.assertIn("<code>close</code>", daily.text)
            self.assertIn("<code>open</code>", daily.text)
            self.assertEqual(browser.get("/datasets/fund_nav").status_code, 200)
            self.assertEqual(browser.get("/datasets/schema_versions").status_code, 404)
            self.assertEqual(browser.get("/v1/datasets/daily/rows").status_code, 404)
            schema = browser.get("/openapi.json").json()
            self.assertEqual(schema["servers"], [{"url": API}])
            self.assertEqual(set(schema["paths"]), {"/v1/datasets", "/v1/datasets/{dataset_id}", "/v1/datasets/{dataset_id}/rows"})
