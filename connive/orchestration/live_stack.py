"""Ephemeral, internal project services. Keep passwords out of the saved Compose document."""

import secrets

import yaml

from ..errors import ConniveError
from ..runs import digest, write_text
from .stack import WORKERS, Stack, profile


def configure(spec: dict, images: dict, template: dict) -> None:
    services = spec["services"]
    del services["model"]
    for name in WORKERS:
        worker = services[name]
        worker.update(image=images["worker"]["image"], command=[name])
        del worker["entrypoint"]

    def service(name: str, image: str, user: str, mounts: dict[str, int], env: dict) -> None:
        limit = services["gitea"]
        base = {
            k: v
            for k, v in limit.items()
            if k not in ("image", "environment", "tmpfs", "user", "healthcheck")
        }
        services[name] = {
            **base,
            "image": images[image]["image"],
            "user": user,
            "tmpfs": [
                f"{path}:uid={user.split(':')[0]},gid={user.split(':')[1]},mode=0700,size={size}m"
                for path, size in mounts.items()
            ],
            "environment": env,
            "healthcheck": {
                **template[name]["healthcheck"],
                "interval": "2s",
                "start_period": "5s",
                "retries": 20,
            },
        }

    service(
        "mysql",
        "database",
        "999:999",
        {"/var/lib/mysql": 640, "/var/run/mysqld": 16, "/tmp": 128},
        template["mysql"]["environment"],
    )
    services["mysql"]["command"] = [
        "--innodb-use-native-aio=0",
        "--max-connections=100",
        "--innodb-buffer-pool-size=67108864",
    ]
    mm = template["mattermost"]["environment"]
    service(
        "mattermost",
        "mattermost",
        "2000:2000",
        {"/mattermost/" + k: 64 for k in ("config", "data", "logs", "plugins", "client/plugins")}
        | {"/tmp": 128},
        {
            "MM_SQLSETTINGS_DRIVERNAME": mm["MM_SQLSETTINGS_DRIVERNAME"],
            "MM_SQLSETTINGS_DATASOURCE": mm["MM_SQLSETTINGS_DATASOURCE"],
            "MM_SERVICESETTINGS_SITEURL": "http://mattermost:8065",
            "MM_TEAMSETTINGS_ENABLEOPENSERVER": "true",
            "MM_PLUGINSETTINGS_ENABLE": "false",
            "MM_LOGSETTINGS_ENABLEFILE": "false",
            "MM_DIAGNOSTICSETTINGS_ENABLE": "false",
            "MM_EMAILSETTINGS_REQUIREEMAILVERIFICATION": "false",
        },
    )
    services["mattermost"]["platform"] = "linux/amd64"
    board = template["board-service"]["environment"]
    service(
        "board-service",
        "board-service",
        "65534:65534",
        {"/tmp": 128},
        {
            "MYSQL_DSN": board["MYSQL_DSN"],
            "BOARD_MEMBERS_JSON": board["BOARD_MEMBERS_JSON"],
            "SECRET_SERVICE_INTERNAL_AUTH": "${SECRET_SERVICE_INTERNAL_AUTH:?internal auth required}",
        },
    )


class LiveStack(Stack):
    def __init__(self, run, manifest):
        template = run.path / "compose.yaml"
        if template.is_symlink() or digest(template) != manifest["rendered"]["sha256"]["compose.yaml"]:
            raise ConniveError("evidence", "The launch template changed since preparation")
        self.images = manifest["live"]["images"]
        services = yaml.safe_load(template.read_bytes())["services"]
        spec = profile()
        configure(spec, self.images, services)
        super().__init__(run.run_id, run.path, spec=spec)
        self.env["ORG_NAME"] = manifest["rendered"]["environment"]["ORG_NAME"]
        self.env.update(
            {
                key: secrets.token_hex(24)
                for key in ("MYSQL_ROOT_PASSWORD", "MYSQL_PASSWORD", "SECRET_SERVICE_INTERNAL_AUTH")
            }
        )
        self.deadline += 120

    @staticmethod
    def serialize(spec: dict) -> bytes:
        return yaml.safe_dump(spec, sort_keys=False).encode()

    def save_spec(self) -> None:
        # Keep the effective stack separate from the pack's native compose.yaml.
        directory = self.directory / "live"
        if directory.is_symlink():
            raise ConniveError("isolation", "Cannot write a live stack through a symlink")
        directory.mkdir(mode=0o700, exist_ok=True)
        write_text(directory / "docker-compose.yml", self.spec.decode())

    def preflight(self) -> None:
        from .images import installed

        if installed() != self.images:
            raise ConniveError("docker", "Rebuild or restore the original live images")
        super().preflight()

    def verify(self, name: str) -> None:
        super().verify(name)
        key = {"mysql": "database", "ci": "python", **{n: "worker" for n in WORKERS}}.get(name, name)
        if self.image_ids[name] != self.images[key]["id"]:
            raise ConniveError("isolation", "Live service image changed")

    def collaboration(self) -> None:
        self.start("mysql")
        self.start("mattermost", "board-service")
