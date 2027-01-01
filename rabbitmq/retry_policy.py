"""Установка политики возврата из retry в локальном кластере AIIP."""

import json
import subprocess
import sys

VHOST = "aiip"
NAME = "aiip-retry-safe"
BASES = (
    "content.pdf-render",
    "content.projects-events",
    "incidents.alerts",
    "incidents.projects-events",
    "integrations.projects-events",
    "notifications.content-events",
    "notifications.incidents-events",
    "notifications.integrations-events",
    "notifications.projects-events",
    "projects.cleanup",
    "projects.deployments",
    "projects.integrations-events",
    "projects.token-usage",
)
DELAYS = (5, 30, 300)
TARGETS = {
    f"{base}.retry-{delay}s": (base, delay) for base in BASES for delay in DELAYS
}
PATTERN = (
    r"\A(?:"
    + "|".join(base.replace(".", r"\.") for base in BASES)
    + r")\.retry-(?:"
    + "|".join(map(str, DELAYS))
    + r")s\z"
)
DEFINITION = {"dead-letter-strategy": "at-least-once", "overflow": "reject-publish"}


def run(*args: str) -> str:
    result = subprocess.run(
        [*sys.argv[2:], *args], check=False, capture_output=True, text=True
    )
    if result.returncode:
        raise SystemExit(
            f"Сбой {args[0]} {args[1]} (rc={result.returncode}), проверьте состояние."
        )
    return result.stdout


def rows(command: str, *fields: str) -> list[dict]:
    data = json.loads(
        run("rabbitmqctl", command, "-p", VHOST, "--formatter", "json", *fields)
    )
    if not isinstance(data, list) or not all(isinstance(row, dict) for row in data):
        raise SystemExit(f"Неизвестный формат {command}")
    return data


def mapping(value: object) -> dict:
    if isinstance(value, str):
        value = json.loads(value)
    if isinstance(value, dict):
        return value
    if isinstance(value, list) and all(
        isinstance(item, list) and len(item) in (2, 3) for item in value
    ):
        return {item[0]: item[-1] for item in value}
    raise SystemExit("Неизвестный формат параметров RabbitMQ")


def inspect_policy() -> bool:
    installed = False
    for row in rows("list_operator_policies"):
        if row["vhost"] != VHOST or row["apply-to"] not in (
            "exchanges",
            "streams",
            "classic_queues",
        ):
            raise SystemExit("Проверьте операторские политики aiip с владельцем.")
    for row in rows("list_policies"):
        if row["vhost"] != VHOST:
            raise SystemExit("Неожиданный vhost")
        if (
            row["apply-to"] in ("exchanges", "streams", "classic_queues")
            and row["name"] != NAME
        ):
            continue
        if (
            row["name"] != NAME
            or row["apply-to"] != "quorum_queues"
            or row["pattern"] != PATTERN
            or row["priority"] != 0
            or mapping(row["definition"]) != DEFINITION
            or installed
        ):
            raise SystemExit(
                "Возможен конфликт политик aiip. Требуется решение владельца."
            )
        installed = True
    return installed


def inspect_queues(installed: bool) -> int:
    queues = {
        q["name"]: q
        for q in rows(
            "list_queues", "name", "type", "state", "arguments", "policy", "messages"
        )
    }
    count = 0
    messages = 0
    for name, (base, delay) in TARGETS.items():
        if name not in queues:
            continue
        queue = queues[name]
        if any(
            queues.get(key, {}).get("type") != "quorum"
            or queues[key]["state"] != "running"
            for key in (name, base)
        ):
            raise SystemExit(f"Проверьте quorum и маршрут {name} → {base}")
        if mapping(queue["arguments"]) != {
            "x-queue-type": "quorum",
            "x-message-ttl": delay * 1000,
            "x-dead-letter-exchange": "",
            "x-dead-letter-routing-key": base,
        } or (queue["policy"] or "") != (NAME if installed else ""):
            raise SystemExit(f"Проверьте аргументы и выбранную политику {name}")
        if not installed and queue["messages"] != 0:
            raise SystemExit(f"Перед установкой дождитесь дренирования {name}")
        messages += queue["messages"]
        count += 1
    print(
        f"aiip: retry {count}/{len(TARGETS)}, messages={messages}, политика: {installed}"
    )
    return count


def main(mode: str) -> None:
    run("rabbitmq-diagnostics", "check_alarms")
    installed = inspect_policy()
    count = inspect_queues(installed)
    if mode == "retry-policy-verify" and (not installed or count != len(TARGETS)):
        raise SystemExit("Неполная топология или нет политики")
    if mode not in ("retry-policy", "retry-policy-existing") or installed:
        return
    if count and mode != "retry-policy-existing":
        raise SystemExit(
            "Для существующих очередей требуется окно обслуживания, см. README"
        )
    run(
        "rabbitmqctl",
        "set_policy",
        "-p",
        VHOST,
        "--apply-to",
        "quorum_queues",
        "--priority",
        "0",
        NAME,
        PATTERN,
        json.dumps(DEFINITION),
    )
    if not inspect_policy() or inspect_queues(True) < count:
        raise SystemExit("Не удалось подтвердить установку")


if __name__ == "__main__":
    main(sys.argv[1])
