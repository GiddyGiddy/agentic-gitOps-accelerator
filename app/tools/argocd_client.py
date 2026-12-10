import json
from urllib.parse import quote

import httpx

MAX_EVENT_ITEMS = 100
MAX_LOG_ITEMS = 200
MAX_LOG_BYTES = 64_000


class ArgoCDClient:
    def __init__(self, base_url: str, token: str, ca_cert_file: str = ""):
        if not base_url.startswith("https://") or not token:
            raise ValueError("Argo CD HTTPS URL and token are required")
        self.client = httpx.Client(
            base_url=base_url.rstrip("/") + "/api/v1/",
            headers={"Authorization": f"Bearer {token}"},
            timeout=30,
            follow_redirects=False,
            verify=ca_cert_file or True,
        )

    def application(self, name: str) -> dict:
        response = self.client.get(f"applications/{quote(name, safe='')}")
        response.raise_for_status()
        return response.json()

    def resource_tree(self, name: str) -> dict:
        response = self.client.get(f"applications/{quote(name, safe='')}/resource-tree")
        response.raise_for_status()
        result = response.json()
        if not isinstance(result, dict):
            raise ValueError("Argo CD returned an invalid resource tree")
        return result

    def resource_events(self, name: str, namespace: str, resource_name: str, uid: str) -> list:
        """Kubernetes events for one resource of the application, through Argo CD's read-only API."""
        response = self.client.get(
            f"applications/{quote(name, safe='')}/events",
            params={"resourceNamespace": namespace, "resourceName": resource_name, "resourceUID": uid},
        )
        response.raise_for_status()
        result = response.json()
        items = result.get("items") if isinstance(result, dict) else None
        if items is None:
            return []
        if not isinstance(items, list):
            raise ValueError("Argo CD returned invalid resource events")
        return items[:MAX_EVENT_ITEMS]

    def pod_logs(self, name: str, namespace: str, pod: str, tail_lines: int = 50) -> list[str]:
        """The last few log lines of a pod, bounded by lines and bytes; callers must classify, not keep, them."""
        lines: list[str] = []
        received = 0
        with self.client.stream(
            "GET", f"applications/{quote(name, safe='')}/logs",
            params={"namespace": namespace, "podName": pod, "resourceName": pod, "kind": "Pod", "group": "",
                    "tailLines": max(1, min(tail_lines, 200)), "follow": "false"},
        ) as response:
            response.raise_for_status()
            for raw in response.iter_lines():
                received += len(raw)
                if received > MAX_LOG_BYTES or len(lines) >= MAX_LOG_ITEMS:
                    break
                try:
                    entry = json.loads(raw)
                except ValueError:
                    continue
                content = entry.get("result", {}).get("content") if isinstance(entry, dict) else None
                if isinstance(content, str):
                    lines.append(content)
        return lines

    def close(self) -> None:
        self.client.close()
