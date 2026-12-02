from machinable import Project


class TestProject(Project):
    def config_global_conf(self, works=False):
        return works

    def version_global_ver(self, works=False):
        return works

    @staticmethod
    def axis_global_axis(n=2):
        return [{"a": i} for i in range(n)]

    @staticmethod
    def axis_global_seeds(q=0):
        return [{"seed": 10 * q + i} for i in range(2)]

    def on_resolve_interface(self, module):
        if module == "@test":
            return "basic", None

        if module == "dummy_version_extend":
            return ["dummy", {"a": 100}], None

        return super().on_resolve_interface(module)

    def on_resolve_mcp_tools(self, tools):
        def project_echo(text: str) -> dict:
            """The text back, with the project the tool runs in."""
            return {"text": text, "project": Project.get().name()}

        resolve_config = tools["resolve_config"]

        def resolve_config_noted(target: str, version: list | None = None) -> dict:
            """machinable's resolve_config, noting that the project's own answered."""
            return {**resolve_config(target, version), "by": "project"}

        served = {
            **tools,
            "project_echo": project_echo,
            "resolve_config": resolve_config_noted,
        }
        del served["delete_source"]
        return served

    def get_host_info(self):
        info = super().get_host_info()
        info["dummy"] = "data"
        return info

    def on_resolve_remotes(self):
        return {
            "!hello": "file+" + self.path("hello.py"),
            "!hello-link": "link+" + self.path("hello.py"),
            "!invalid": "test",
            "!multi": ["file+" + self.path("hello.py"), "!hello-link"],
            "!multichain": ["file+" + self.path("hello.py"), "!multi"],
            "!multi-invalid": ["file+" + self.path("hello.py"), "!invalid"],
        }
