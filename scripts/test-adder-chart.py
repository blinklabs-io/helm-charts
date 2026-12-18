#!/usr/bin/env python3
"""Check the Adder command, pod settings and Service in rendered manifests."""

from pathlib import Path
import subprocess
import unittest

import yaml


CHART = Path(__file__).resolve().parents[1] / "charts/adder"
DEFAULT_COMMAND = ["adder", "--config", "/adder/config.yaml"]


def render(*args):
    return subprocess.run(
        ["helm", "template", "example", str(CHART), *args],
        capture_output=True, text=True,
    )


class AdderChartTests(unittest.TestCase):
    def deployment(self, *args):
        result = render(*args)
        self.assertEqual(result.returncode, 0, result.stderr)
        objects = {obj["kind"]: obj for obj in yaml.safe_load_all(result.stdout)}
        pod = objects["Deployment"]["spec"]["template"]["spec"]
        return objects, pod, pod["containers"][0]

    def test_default(self):
        objects, pod, container = self.deployment()
        self.assertIn("Service", objects)
        self.assertEqual(container["command"], DEFAULT_COMMAND)
        self.assertNotIn("args", container)
        self.assertNotIn("resources", container)
        image = yaml.safe_load((CHART / "values.yaml").read_text())["image"]
        version = yaml.safe_load((CHART / "Chart.yaml").read_text())["appVersion"]
        self.assertEqual(image["tag"], version)
        self.assertEqual(container["image"], f'{image["repository"]}:{image["tag"]}')
        self.assertEqual(len(pod["volumes"]), 1)

    def test_upgrade_without_service_flag(self):
        # Null removes the new default, as when Helm reuses the old values.
        objects, _, _ = self.deployment("--set", "service.enabled=null")
        self.assertIn("Service", objects)

    def test_worker(self):
        fixture = CHART / "ci/worker-values.yaml"
        values = yaml.safe_load(fixture.read_text())
        digest = "sha256:" + "a" * 64
        objects, pod, container = self.deployment(
            "-f", str(fixture), "--set-string", f"image.digest={digest}",
            "--set-string", "image.repository=example.org/worker",
        )
        self.assertNotIn("Service", objects)
        self.assertEqual(container["image"], f"example.org/worker@{digest}")
        self.assertEqual(container["command"], DEFAULT_COMMAND)
        self.assertEqual(container["args"], values["args"])
        self.assertEqual(container["resources"], values["resources"])
        self.assertEqual(container["env"], [
            {"name": "SSL_CERT_FILE", "value": "/etc/adder-ca/ca.crt"},
            *values["extraEnv"],
        ])
        self.assertEqual(container["volumeMounts"][0]["mountPath"], "/adder")
        self.assertEqual(container["volumeMounts"][1:], values["extraVolumeMounts"])
        self.assertEqual(pod["volumes"][0]["name"], "config-volume")
        self.assertEqual(pod["volumes"][1:], values["extraVolumes"])

    def test_command_override(self):
        _, _, container = self.deployment(
            "--set-json", 'command=["/bin/adder"]',
            "--set-json", 'args=["--config", "/a b/c.yaml"]',
        )
        self.assertEqual(container["command"], ["/bin/adder"])
        self.assertEqual(container["args"], ["--config", "/a b/c.yaml"])

    def test_malformed_digest(self):
        result = render("--set-string", "image.digest=sha256:bad")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("image.digest", result.stderr)


if __name__ == "__main__":
    unittest.main()
