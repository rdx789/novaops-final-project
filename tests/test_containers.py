"""What the packaging promises, checked by reading the files (no Docker needed): who holds model credentials, who runs as
root, what is published, how images are tagged. The live proof is in the README (`docker compose ... exec api env`)."""
import os
import re
import unittest

import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def read(path):
    with open(os.path.join(ROOT, path), encoding="utf-8") as f:
        return f.read()


COMPOSE = yaml.safe_load(read("compose.yaml"))
SERVICES = COMPOSE["services"]
DOCKERFILE = read("Dockerfile")


def stage(name: str) -> str:
    """The instructions of one Dockerfile stage, comments removed (a comment before the next FROM belongs to no stage)."""
    parts = re.split(r"(?m)^FROM .* AS (\w+)\s*$", DOCKERFILE)
    text = dict(zip(parts[1::2], parts[2::2]))[name]
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))


class CredentialBoundary(unittest.TestCase):
    def test_only_the_gateway_and_mcp_hold_aws_variables(self):
        holders = {name for name, svc in SERVICES.items() if any(k.startswith("AWS_") for k in svc.get("environment", {}))}
        self.assertEqual(holders, {"gateway", "mcp"})

    def test_mcp_keeps_embedding_access_only(self):
        env = SERVICES["mcp"]["environment"]
        self.assertIn("BEDROCK_EMBEDDING_MODEL_ID", env)
        self.assertNotIn("BEDROCK_MODEL_ID", env)

    def test_api_and_worker_have_no_model_id_no_aws_and_only_the_gateway_route(self):
        for name in ("api", "worker"):
            env = SERVICES[name]["environment"]
            self.assertEqual(env["MODEL_BACKEND"], "gateway", name)
            self.assertEqual(env["LITELLM_MODEL"], "novaops-approved", name)
            self.assertFalse([k for k in env if k.startswith("AWS_") or k == "BEDROCK_MODEL_ID"], name)
            self.assertNotIn("env_file", SERVICES[name], name)  # a blanket env_file would hand them the whole .env

    def test_no_aws_text_in_the_api_and_worker_image_definitions(self):
        for name in ("api", "worker"):
            self.assertNotIn("AWS", stage(name), name)

    def test_the_gateway_has_exactly_one_approved_alias_and_no_wildcard(self):
        cfg = yaml.safe_load(read("docker/gateway-config.yaml"))
        self.assertEqual([m["model_name"] for m in cfg["model_list"]], ["novaops-approved"])
        self.assertNotIn("*", read("docker/gateway-config.yaml").replace("# ", "").split("model_list:")[1].split("litellm_settings")[0])

    def test_secrets_are_never_baked_into_a_build(self):
        ignored = read(".dockerignore").split()
        self.assertIn(".env", ignored)
        self.assertNotIn("COPY .env", DOCKERFILE)
        self.assertNotRegex(read("compose.yaml"), r"sk-[A-Za-z0-9]{8,}|AKIA[A-Z0-9]{12,}")


class Packaging(unittest.TestCase):
    def test_every_runtime_image_drops_root(self):
        for name in ("mcp", "api", "worker", "gateway"):
            self.assertRegex(stage(name), r"(?m)^USER (appuser|gateway)$", name)

    def test_images_are_tagged_with_the_commit(self):
        for name, svc in SERVICES.items():
            self.assertIn("${GIT_SHA:-dev}", svc["image"], name)
        self.assertIn("ARG GIT_SHA", DOCKERFILE)

    def test_only_the_api_publishes_a_port_and_only_on_loopback(self):
        published = {name: svc["ports"] for name, svc in SERVICES.items() if "ports" in svc}
        self.assertEqual(list(published), ["api"])
        self.assertTrue(all(p.startswith("127.0.0.1:") for p in published["api"]))

    def test_the_api_image_ships_no_corpus_and_no_vector_index(self):
        self.assertNotIn("COPY data", stage("api"))
        reqs = read("docker/requirements-api.txt").lower()
        self.assertNotIn("faiss", reqs)
        self.assertNotIn("numpy", reqs)

    def test_the_worker_is_its_own_entry_point_and_image(self):
        self.assertIn("worker.renewal_worker", stage("worker"))
        self.assertNotEqual(SERVICES["worker"]["build"]["target"], SERVICES["api"]["build"]["target"])

    def test_api_waits_for_its_dependencies_to_be_healthy_and_reports_readiness(self):
        api = SERVICES["api"]
        self.assertEqual({k: v["condition"] for k, v in api["depends_on"].items()},
                         {"mcp": "service_healthy", "gateway": "service_healthy"})
        self.assertIn("/ready", " ".join(api["healthcheck"]["test"]))
        self.assertIn("/health'", stage("api"))  # the image's own check is the cheap liveness one

    def test_state_lives_on_volumes(self):
        self.assertEqual(set(COMPOSE["volumes"]), {"rag-cache", "agent-data", "renewal-data"})


if __name__ == "__main__":
    unittest.main()
