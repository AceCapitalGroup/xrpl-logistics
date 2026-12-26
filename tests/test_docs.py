"""
The docs must keep up with the code. Offline.

Every public function of a feature module is named on its page, every link
between the pages leads somewhere, and every saved run a page names exists.
"""
import glob
import importlib
import inspect
import os
import re
import sys
import unittest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

MODULES = ("tender", "bol", "paydelivery", "factoring", "identity", "driverkey", "eld",
           "detention", "fuel", "livestock", "roadside", "payee", "fmcsa")
PAGES = (["README.md", "examples/README.md"]
         + sorted(os.path.relpath(path, HERE)
                  for path in glob.glob(os.path.join(HERE, "docs", "**", "*.md"), recursive=True)))


def read(path):
    with open(os.path.join(HERE, path)) as handle:
        return handle.read()


class DocsTest(unittest.TestCase):

    def test_every_public_function_is_on_its_module_page(self):
        for name in MODULES:
            module = importlib.import_module("xrpl_logistics." + name)
            page = read(f"docs/modules/{name}.md")
            for function, made in vars(module).items():
                if (inspect.isfunction(made) and made.__module__ == module.__name__
                        and not function.startswith("_")):
                    with self.subTest(module=name, function=function):
                        self.assertRegex(page, r"(?<!\w)" + re.escape(function) + r"(?!\w)")

    def test_every_module_has_a_page_an_example_and_a_row_in_the_readme(self):
        readme = read("README.md")
        for name in MODULES:
            with self.subTest(module=name):
                self.assertTrue(os.path.exists(os.path.join(HERE, "docs", "modules", name + ".md")))
                self.assertIn(f"(docs/modules/{name}.md)", readme)
        index = read("examples/README.md")
        for path in glob.glob(os.path.join(HERE, "examples", "[0-9]*.py")):
            with self.subTest(example=os.path.basename(path)):
                self.assertIn(os.path.basename(path), index)

    def test_links_between_pages_lead_somewhere(self):
        for page in PAGES:
            for target in re.findall(r"\]\(([^)#\s]+)(?:#[^)]*)?\)", read(page)):
                if target.startswith("http"):
                    continue
                with self.subTest(page=page, link=target):
                    self.assertTrue(os.path.exists(os.path.normpath(
                        os.path.join(HERE, os.path.dirname(page), target))))

    def test_saved_runs_named_on_a_page_exist(self):
        for page in PAGES:
            for target in re.findall(r"`(results/[\w.]+)`", read(page)):
                with self.subTest(page=page, run=target):
                    self.assertTrue(os.path.exists(os.path.join(HERE, target)))


if __name__ == "__main__":
    unittest.main()
