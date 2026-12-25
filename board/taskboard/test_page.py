"""前端离线契约检查。只读相邻页面，直接执行 python3 -B test_page.py。"""
from html.parser import HTMLParser
from pathlib import Path
import unittest


class Page(HTMLParser):
    def __init__(self):
        super().__init__()
        self.controls = {}
        self.scripts = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if "id" in attrs:
            self.controls[attrs["id"]] = (tag, attrs)

    def handle_data(self, data):
        if self.lasttag == "script":
            self.scripts.append(data)


class PageTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        page = Page()
        page.feed(Path(__file__).with_name("index.html").read_text(encoding="utf-8"))
        page.close()
        cls.controls = page.controls
        cls.js = "\n".join(page.scripts)

    def section(self, start, end):
        first = self.js.index(start)
        return self.js[first:self.js.index(end, first + len(start))]

    def test_project_picker(self):
        trigger, attrs = self.controls["project"]
        self.assertEqual((trigger, attrs["aria-controls"]), ("button", "project-picker"))
        self.assertEqual(self.controls["project-picker"][0], "dialog")
        query = self.controls["project-query"][1]
        self.assertEqual(query["role"], "combobox")
        self.assertEqual(self.controls[query["aria-controls"]][1]["role"], "listbox")
        chooser = self.section("function createChooser(", "const modelPicker =")
        for token in ("createChooser('project','project'", "aria-activedescendant", "aria-selected",
                      "node.setAttribute(optionAttr,value)", "make('bdi','',label)", "box.scrollTop",
                      "projectSummary(index, entries)", "ArrowDown", "Enter", "Escape"):
            self.assertIn(token, chooser)

    def test_project_kinds(self):
        read = self.section("function readSnapshot(", "const attentionStates")
        self.assertIn("task.projectKind === undefined", read)
        self.assertIn("task.project.trim() ? 'named' : 'missing'", read)
        self.assertIn("['named','missing','withheld'].includes(task.projectKind)", read)
        self.assertIn("if (task.projectKind !== 'named') task.thread = ''", read)
        self.assertNotIn("未归类", read)
        projects = self.section("function projectKey(", "const $ =")
        for token in ("'named:' + task.project", "key === 'missing'", "key === 'withheld'",
                      "未填项目", "名称受限", "entries.has(key)", "named--", "index.get(key).total",
                      "facet(project, key, projectLabel(key))", "key === options.project"):
            self.assertIn(token, projects)
        self.assertIn("field === 'project' ? projectKey(current)", self.js)
        self.assertIn("$('project').value = point.project || ''", self.js)
        self.assertIn("projectKey(task) !== projectKey(old)", self.js)

    def test_title_model(self):
        row = self.section("function buildRow(", "row.onclick = activateRow")
        self.assertIn("paintLine(model, execution(task))", row)
        self.assertIn("row.append(model, title,", row)
        self.assertIn("el('title').before(byline)", self.js)
        selection = self.section("function selection(", "function reference(")
        self.assertIn("pressedIndex()", selection)
        self.assertIn("execution(task,index)", selection)
        self.assertIn("task.rounds.length ? {} : execution(task)", selection)
        detail = self.section("function paintDetail(", "function matchesFor(")
        self.assertIn("const rec = selection(current)", detail)
        self.assertIn("paintLine(headline,rec)", detail)


if __name__ == "__main__":
    unittest.main()
