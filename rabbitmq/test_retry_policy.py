import json
import re
import unittest
from unittest.mock import patch

import retry_policy as policy


class RetryPolicyTest(unittest.TestCase):
    def setUp(self) -> None:
        self.rules = []
        self.operators = []
        self.queues = []
        self.writes = 0
        self.rule = {
            "vhost": "aiip",
            "name": "aiip-retry-safe",
            "pattern": policy.PATTERN,
            "apply-to": "quorum_queues",
            "priority": 0,
            "definition": {
                "dead-letter-strategy": "at-least-once",
                "overflow": "reject-publish",
            },
        }
        self.enterContext(patch.object(policy, "run", self.command))

    def command(self, tool: str, command: str, *args: str) -> str:
        if tool == "rabbitmq-diagnostics":
            self.assertEqual(command, "check_alarms")
            return ""
        self.assertEqual((tool, *args[:2]), ("rabbitmqctl", "-p", "aiip"))
        if command == "set_policy":
            self.writes += 1
            self.assertEqual(
                args[2:-1],
                (
                    "--apply-to",
                    "quorum_queues",
                    "--priority",
                    "0",
                    "aiip-retry-safe",
                    policy.PATTERN,
                ),
            )
            self.assertEqual(json.loads(args[-1]), self.rule["definition"])
            self.rules.append(self.rule)
            for queue in self.queues:
                if queue["name"] in policy.TARGETS:
                    queue["policy"] = policy.NAME
            return ""
        return json.dumps(
            {
                "list_policies": self.rules,
                "list_operator_policies": self.operators,
                "list_queues": self.queues,
            }[command]
        )

    def populate(self) -> None:
        for base in policy.BASES:
            self.queues.append({"name": base, "type": "quorum", "state": "running"})
            for delay in (5, 30, 300):
                self.queues.append(
                    {
                        "name": f"{base}.retry-{delay}s",
                        "type": "quorum",
                        "state": "running",
                        "policy": policy.NAME if self.rules else "",
                        "messages": 0,
                        "arguments": {
                            "x-queue-type": "quorum",
                            "x-message-ttl": delay * 1000,
                            "x-dead-letter-exchange": "",
                            "x-dead-letter-routing-key": base,
                        },
                    }
                )

    def test_alarm_blocks_installation(self) -> None:
        with patch.object(policy, "run", side_effect=SystemExit("alarm")) as run:
            with self.assertRaisesRegex(SystemExit, "alarm"):
                policy.main("retry-policy-existing")
            run.assert_called_once_with("rabbitmq-diagnostics", "check_alarms")

    def test_scope(self) -> None:
        pattern = re.compile(policy.PATTERN.replace(r"\z", r"\Z"))
        self.assertEqual(len(policy.TARGETS), 39)
        for name in policy.TARGETS:
            self.assertRegex(name, pattern)
            for other in (
                "x" + name,
                name + "\n",
                name + ".dead",
                name.replace(".", "x"),
            ):
                self.assertNotRegex(other, pattern)
        for base in policy.BASES:
            for suffix in ("", ".dead", ".retry", ".retry-10s"):
                self.assertNotRegex(base + suffix, pattern)
        for base in (
            "users.auth-events",
            "email.bulk",
            "email.transactional",
            "email.urgent",
            "projects.other",
            "content.deployments",
            "incidents.alerts.extra",
        ):
            for suffix in (".retry", ".retry-5s", ".retry-30s", ".retry-300s"):
                self.assertNotRegex(base + suffix, pattern)

    def test_before_declarations(self) -> None:
        policy.main("retry-policy-plan")
        self.assertEqual(self.writes, 0)
        policy.main("retry-policy")
        with self.assertRaises(SystemExit):
            policy.main("retry-policy-verify")
        self.populate()
        policy.main("retry-policy-verify")
        policy.main("retry-policy")
        self.assertEqual(self.writes, 1)
        self.queues[-1]["policy"] = "other"
        with self.assertRaises(SystemExit):
            policy.main("retry-policy-verify")

    def test_existing(self) -> None:
        self.populate()
        with self.assertRaises(SystemExit):
            policy.main("retry-policy")
        for field, value in (
            ("messages", 1),
            ("policy", "other"),
            ("type", "classic"),
            ("arguments", {}),
            ("state", "down"),
        ):
            with (
                patch.dict(self.queues[-1], {field: value}),
                self.assertRaises(SystemExit),
            ):
                policy.main("retry-policy-existing")
        self.assertEqual(self.writes, 0)
        policy.main("retry-policy-existing")
        policy.main("retry-policy")
        self.assertEqual(self.writes, 1)

    def test_conflicts(self) -> None:
        for change in (
            {"pattern": ".*"},
            {"priority": 1},
            {"definition": {}},
            {"name": "other"},
            {"vhost": "/"},
        ):
            self.rules = [self.rule | change]
            with self.assertRaises(SystemExit):
                policy.main("retry-policy")
        self.rules = []
        self.operators.append(self.rule)
        with self.assertRaises(SystemExit):
            policy.main("retry-policy")
        self.assertEqual(self.writes, 0)


if __name__ == "__main__":
    unittest.main()
