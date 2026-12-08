import asyncio
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch


BACKEND_DIR = Path(__file__).parents[1] / "fastapi-app"
sys.path.insert(0, str(BACKEND_DIR))

import services.knowledge_service as knowledge_module  # noqa: E402
from services.rag.core.access import AccessPrincipal  # noqa: E402
from services.knowledge_service import (  # noqa: E402
    KnowledgeService,
    _approx_token_len,
    _chunk_paragraphs,
    _preprocess_pdf_markdown,
    _split_paragraphs_with_headings,
)


class FakeMarkdownConverter:
    def __init__(self, markdown="# 标题\n\nMarkItDown 内容"):
        self.markdown = markdown
        self.calls = []

    def convert_stream(self, stream, **kwargs):
        self.calls.append({"bytes": stream.read(), "kwargs": kwargs})
        return SimpleNamespace(markdown=self.markdown)




class FakeSearchCollection:
    def __init__(self):
        self.query_payload = None

    def count(self):
        return 2

    def query(self, **kwargs):
        self.query_payload = kwargs
        return {
            "documents": [["第一段", "第二段"]],
            "metadatas": [[
                {"doc_id": "doc-a", "filename": "a.md", "heading_path": "Root"},
                {"filename": "b.md"},
            ]],
            "distances": [[0.1, 0.4]],
        }


class KnowledgeServiceTests(unittest.TestCase):
    def setUp(self):
        self.config_patch = patch.dict(
            knowledge_module.AI_CONFIG,
            {
                "vector_store_provider": "chroma",
                "qdrant_mode": "local",
                "rag_release_smoke_required": False,
            },
            clear=False,
        )
        self.config_patch.start()

    def tearDown(self):
        self.config_patch.stop()


    def test_release_manifest_missing_acl_is_fail_closed(self):
        service = object.__new__(KnowledgeService)
        service._artifact_repository = SimpleNamespace(
            releases=SimpleNamespace(
                active=lambda: {"release_id": "release-1"},
                get=lambda _release_id: {
                    "document_ids": ["allowed", "missing-acl"],
                    "access_policies": {
                        "allowed": {
                            "visibility": "internal",
                            "allowed_roles": ["用户"],
                        }
                    },
                },
            )
        )

        allowed = service.allowed_document_ids(
            AccessPrincipal(user_id=7, role="用户")
        )

        self.assertEqual(allowed, {"allowed"})

    def test_search_consistency_validation_is_cached_per_release(self):
        service = KnowledgeService(markdown_converter=FakeMarkdownConverter())
        active = {"release_id": "release-1"}
        service.current_release_id = Mock(
            side_effect=lambda: active["release_id"]
        )
        service.active_vector_store_provider = Mock(return_value="chroma")
        service.validate_embedding_config = Mock(return_value={
            "consistent": True,
            "issues": [],
        })

        self.assertTrue(service._ensure_consistent_or_warn("search-1"))
        self.assertTrue(service._ensure_consistent_or_warn("search-2"))
        service.validate_embedding_config.assert_called_once_with()

        active["release_id"] = "release-2"
        self.assertTrue(service._ensure_consistent_or_warn("search-3"))
        self.assertEqual(service.validate_embedding_config.call_count, 2)

    def test_pdf_preprocessing_removes_repeated_boundaries_and_detects_titles(self):
        markdown = """实验室手册
1. 接入流程
第一页正文。
内部资料
第 1 页
实验室手册
2. Windows 配置
第二页正文。
内部资料
第 2 页
实验室手册
2.1 安装客户端
第三页正文。
内部资料
第 3 页"""

        cleaned, diagnostics = _preprocess_pdf_markdown(markdown)

        self.assertEqual(diagnostics["page_count"], 3)
        self.assertEqual(diagnostics["page_markers_removed"], 3)
        self.assertEqual(diagnostics["headers_removed"], 2)
        self.assertEqual(diagnostics["footers_removed"], 3)
        self.assertEqual(diagnostics["detected_title_count"], 3)
        self.assertEqual(cleaned.count("实验室手册"), 1)
        self.assertNotIn("内部资料", cleaned)
        self.assertIn("# 1. 接入流程", cleaned)
        self.assertIn("## 2.1 安装客户端", cleaned)

    def test_pdf_title_recognition_does_not_promote_numbered_sentences(self):
        markdown = """1. 安装客户端并重新启动服务。

3. 故障排查

正文"""

        cleaned, diagnostics = _preprocess_pdf_markdown(markdown)

        self.assertTrue(cleaned.startswith("1. 安装客户端并重新启动服务。"))
        self.assertIn("# 3. 故障排查", cleaned)
        self.assertEqual(diagnostics["detected_title_count"], 1)

    def test_pdf_preview_does_not_create_embeddings_or_write_collection(self):
        service = KnowledgeService(
            markdown_converter=FakeMarkdownConverter("1. 接入流程\n\n正文内容"),
        )
        service._get_embeddings = Mock()

        service.parser_isolation_enabled = False
        preview = asyncio.run(
            service.preview_document_async(b"pdf bytes", "manual.pdf")
        )

        self.assertEqual(preview["extension"], ".pdf")
        self.assertEqual(preview["diagnostics"]["detected_title_count"], 1)
        self.assertEqual(preview["diagnostics"]["chunk_count"], 1)
        self.assertIn("# 1. 接入流程", preview["preview_markdown"])
        service._get_embeddings.assert_not_called()

    def test_approx_token_len_supports_mixed_chinese_and_english(self):
        # 中文字符和空白分词的估算会同时计入中文词组，保持与参考策略一致。
        self.assertEqual(_approx_token_len("工业 AI anomaly detection"), 6)
        self.assertEqual(_approx_token_len(""), 0)

    def test_split_paragraphs_tracks_heading_path_and_ignores_code_fences(self):
        markdown = (
            "# Root\n\n"
            "intro\n\n"
            "## Section\n\n"
            "body\n\n"
            "```python\n"
            "# not a heading\n"
            "print('x')\n"
            "```\n\n"
            "### Detail\n\n"
            "detail body"
        )

        paragraphs = _split_paragraphs_with_headings(markdown)

        self.assertEqual([p["heading_path"] for p in paragraphs], ["Root", "Root > Section", "Root > Section", "Root > Section > Detail"])
        self.assertEqual(paragraphs[0]["content"], "intro")
        self.assertIn("# not a heading", paragraphs[2]["content"])
        self.assertEqual(paragraphs[3]["heading_markdown"], "# Root\n## Section\n### Detail")

    def test_chunk_paragraphs_uses_complete_paragraph_overlap(self):
        paragraphs = [
            {"content": "甲乙", "start": 0, "end": 2, "heading_path": None},
            {"content": "丙丁", "start": 3, "end": 5, "heading_path": None},
            {"content": "戊己", "start": 6, "end": 8, "heading_path": None},
        ]

        chunks = _chunk_paragraphs(paragraphs, chunk_tokens=6, overlap_tokens=3)

        self.assertEqual(len(chunks), 2)
        self.assertEqual(chunks[0]["content"], "甲乙\n\n丙丁")
        self.assertEqual(chunks[1]["content"], "丙丁\n\n戊己")
        self.assertEqual(chunks[1]["paragraph_count"], 2)

    def test_prepare_document_uses_binary_stream_and_filename_metadata(self):
        converter = FakeMarkdownConverter()
        service = KnowledgeService(markdown_converter=converter)

        result = service.prepare_document(b"original bytes", "folder\\report.TXT")

        self.assertEqual(result["markdown"], "# 标题\n\nMarkItDown 内容")
        self.assertEqual(converter.calls[0]["bytes"], b"original bytes")
        kwargs = converter.calls[0]["kwargs"]
        if "stream_info" in kwargs:
            self.assertEqual(kwargs["stream_info"].filename, "report.TXT")
            self.assertEqual(kwargs["stream_info"].extension, ".txt")
        else:
            self.assertEqual(kwargs["file_extension"], ".txt")


    def test_embeddings_are_ordered_normalized_and_typed_as_documents(self):
        service = KnowledgeService(
            embedding_model="text-embedding-v2",
            embedding_batch_size=2,
            embedding_max_retries=0,
        )
        response = SimpleNamespace(
            status_code=200,
            output={
                "embeddings": [
                    {"text_index": 1, "embedding": [0, 3]},
                    {"text_index": 0, "embedding": [4, 0]},
                ]
            },
        )

        with patch("services.knowledge_service.TextEmbedding.call", return_value=response) as call:
            vectors = service._get_embeddings(["第一段", "第二段"])

        self.assertEqual(vectors, [[1.0, 0.0], [0.0, 1.0]])
        self.assertEqual(call.call_args.kwargs["text_type"], "document")
        self.assertEqual(service._probed_dim, 2)

    def test_embeddings_retry_transient_failure_and_query_type(self):
        service = KnowledgeService(
            embedding_model="text-embedding-v2",
            embedding_max_retries=1,
            embedding_retry_backoff_seconds=0,
        )
        transient = SimpleNamespace(status_code=503, message="temporarily unavailable")
        success = SimpleNamespace(
            status_code=200,
            output={"embeddings": [{"text_index": 0, "embedding": [3, 4]}]},
        )

        with patch(
            "services.knowledge_service.TextEmbedding.call",
            side_effect=[transient, success],
        ) as call:
            vectors = service._get_embeddings(["查询"], text_type="query")

        self.assertEqual(vectors, [[0.6, 0.8]])
        self.assertEqual(call.call_count, 2)
        self.assertEqual(call.call_args.kwargs["text_type"], "query")

    def test_search_clamps_top_k_and_exposes_cosine_similarity(self):
        service = KnowledgeService(embedding_model="text-embedding-v2")
        collection = FakeSearchCollection()
        service._collection = collection
        service._ensure_consistent_or_warn = Mock(return_value=True)
        service._get_embeddings = Mock(return_value=[[1.0, 0.0]])

        results = service.search_documents("查询", top_k=99)

        self.assertEqual(collection.query_payload["n_results"], 2)
        service._get_embeddings.assert_called_once_with(["查询"], text_type="query")
        self.assertAlmostEqual(results[0]["score"], 0.9)
        self.assertAlmostEqual(results[0]["distance"], 0.1)
        self.assertEqual(results[0]["doc_id"], "doc-a")
        self.assertEqual(results[0]["heading_path"], "Root")

    def test_list_document_chunks_reads_existing_chroma_without_embeddings(self):
        service = KnowledgeService(embedding_model="text-embedding-v2")
        collection = Mock()
        collection.get.return_value = {
            "documents": ["分块正文"],
            "metadatas": [{
                "doc_id": "doc-1",
                "filename": "manual.md",
                "chunk_index": 2,
                "heading_path": "排障",
            }],
        }
        service._collection = collection
        service._ensure_consistent_or_warn = Mock(return_value=True)

        chunks = service.list_document_chunks()

        self.assertEqual(chunks[0]["content"], "分块正文")
        self.assertEqual(chunks[0]["chunk_index"], 2)
        collection.get.assert_called_once_with(include=["documents", "metadatas"])



    def test_prepare_document_rejects_unsupported_extensions_before_conversion(self):
        converter = FakeMarkdownConverter()
        service = KnowledgeService(markdown_converter=converter)

        with self.assertRaisesRegex(ValueError, "不支持的文件格式"):
            service.prepare_document(b"content", "script.exe")

        self.assertEqual(converter.calls, [])





    def test_reconcile_metadata_reports_healthy_and_mismatched_documents(self):
        import services.knowledge_service as knowledge_module

        with tempfile.TemporaryDirectory() as db_path:
            with patch.object(knowledge_module, "CHROMA_PATH", db_path):
                service = KnowledgeService(
                    embedding_model="text-embedding-v2",
                    markdown_converter=FakeMarkdownConverter("# 手册\n\n内容"),
                )
                doc_id = "doc-reconcile"
                service.collection.add(
                    ids=[f"{doc_id}_0"],
                    embeddings=[[1.0, 0.0]],
                    documents=["内容"],
                    metadatas=[{
                        "doc_id": doc_id,
                        "filename": "manual.md",
                        "chunk_index": 0,
                    }],
                )
                service.validate_embedding_config = Mock(return_value={
                    "consistent": True,
                    "issues": [],
                })
                sql_row = {
                    "id": 1,
                    "filename": doc_id,
                    "original_name": "manual.md",
                    "chunk_count": 1,
                }

                healthy = service.reconcile_metadata([sql_row])
                mismatched = service.reconcile_metadata([
                    {**sql_row, "chunk_count": 2},
                ])

                self.assertTrue(healthy["healthy"])
                self.assertEqual(healthy["status"], "healthy")
                self.assertFalse(mismatched["healthy"])
                self.assertIn(
                    "chunk_count_mismatch",
                    [issue["code"] for issue in mismatched["issues"]],
                )


if __name__ == "__main__":
    unittest.main()
