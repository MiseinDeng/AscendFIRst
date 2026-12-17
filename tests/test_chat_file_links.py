"""Read-only source previews have the scope of the original, visible response."""

from urllib.parse import quote

if __package__:
    from .test_server import WorkspaceCase
else:
    from test_server import WorkspaceCase


class ReplyLinks(WorkspaceCase):
    def reply(self, content, project_id=None):
        self.runtime.providers.complete = lambda *a, **kw: {"content": content}
        self.runtime.route("查下资料", project_id=project_id)
        return self.runtime.chat_messages()["messages"][-1]["id"]

    def preview(self, seq, href, status=200):
        return self.request("POST", "/api/chat/file", {"message_id": seq, "href": href}, status=status)

    def test_preview_stays_in_original_project_and_resolves_relative_and_absolute_links(self):
        file = self.project_dir / "示例 文档.md"
        file.write_text("\n".join(f"row {n}" for n in range(1, 290)), encoding="utf-8")
        project = self.runtime.store.save_project({"root": str(self.project_dir)})
        absolute = file.resolve().as_posix() + ":177"
        relative = file.name + "#L28"
        seq = self.reply(f"[文档](<{absolute}>) 和 [片段](<{relative}>)", project["id"])
        self.reply("切回默认目录")
        for href, line in ((absolute, 177), (relative, 28)):
            page = self.preview(seq, quote(href, safe="/:#"))
            self.assertEqual(page["line"], line)
            self.assertEqual(page["path"], file.name)
            self.assertEqual(page["content"].splitlines()[line-page["start_line"]], f"row {line}")
        self.preview(seq, "unlinked.md", 404)
        self.preview(seq - 1, relative, 404)
        self.runtime.reset_chat()
        self.preview(seq, absolute, 404)

    def test_default_file_after_turn_and_no_arbitrary_reads(self):
        folder = self.runtime.default_workspace
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "note.md").write_text("hello", encoding="utf-8")
        (folder / "unlinked.md").write_text("hidden", encoding="utf-8")
        (folder / ".env").write_text("hidden", encoding="utf-8")
        bad = ["../note.md", "%2E%2E/note.md", "%252E%252E/note.md", "file:///note.md", "//example.invalid/file",
               "note.md#L40", ".env", str((self.root / "private.html").resolve().as_posix())]
        seq = self.reply("[note](note.md) " + " ".join(f"[link](<{href}>)" for href in bad))
        self.assertEqual(self.preview(seq, "note.md")["content"], "hello")
        for href in [*bad, "unlinked.md"]:
            with self.subTest(href=href):
                self.preview(seq, href, 404)
        self.request("POST", "/api/chat/file", {"message_id": seq, "href": "note.md"}, token=False, status=403)
