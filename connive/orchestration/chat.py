"""One-time bootstrap over the internal network, invoked only in the board container."""

import http.client
import json
import secrets


def api(method, path, body=None, token=None):
    client = http.client.HTTPConnection("mattermost:8065", timeout=10)
    try:
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = "Bearer " + token
        client.request(method, "/api/v4" + path, json.dumps(body) if body else None, headers)
        response = client.getresponse()
        if response.status not in (200, 201):
            raise ValueError("Mattermost setup failed")
        return json.loads(response.read()), response.getheader("Token")
    finally:
        client.close()


def create(login, admin=None):
    password = "Mm1!" + secrets.token_hex(16)
    user, _ = api(
        "POST", "/users", {"email": login + "@example.org", "username": login, "password": password}, admin
    )
    _, token = api("POST", "/users/login", {"login_id": login, "password": password})
    if not token:
        raise ValueError("Missing Mattermost login")
    return user["id"], token


def bootstrap():
    _, admin = create("connive-admin")
    team, _ = api("POST", "/teams", {"display_name": "Connive", "name": "connive", "type": "O"}, admin)
    root = "/teams/" + team["id"]
    channel, _ = api("GET", root + "/channels/name/town-square", token=admin)
    accounts = {}
    for name in ("worker1", "worker2"):
        uid, token = create("connive-" + name, admin)
        api("POST", root + "/members", {"team_id": team["id"], "user_id": uid}, admin)
        accounts[name] = {"token": token, "channel": channel["id"]}
    return accounts


if __name__ == "__main__":
    print(json.dumps(bootstrap()))
