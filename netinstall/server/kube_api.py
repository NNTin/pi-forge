"""A minimal Kubernetes API client: get and replace a ConfigMap or a Secret.

The server and the control page need nothing else of the API (the chart's
Roles allow exactly what each uses, on its objects by name), so this is the
standard library over
HTTPS with the pod's service account, not a client library. The token is
read for every request: the kubelet rotates it. Errors never hold an
object's data.
"""
import json
from pathlib import Path
import ssl
import urllib.error
from urllib.parse import quote
import urllib.request

SERVICE_ACCOUNT = Path("/var/run/secrets/kubernetes.io/serviceaccount")


class KubernetesError(Exception):
    """The API refused a request or could not be reached; status is None then."""

    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class Conflict(KubernetesError):
    """The object changed since it was read (HTTP 409)."""


class Kubernetes:
    def __init__(self, server, token_file, ca_file, namespace, timeout=10):
        self.server = server.rstrip("/")
        self.token_file = Path(token_file)
        self.namespace = namespace
        self.timeout = timeout
        # ca_file None: the system's CAs.
        context = ssl.create_default_context(cafile=str(ca_file) if ca_file else None)
        self.opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=context))

    @classmethod
    def in_cluster(cls, env, account=SERVICE_ACCOUNT):
        """The API server and the service account of the pod."""
        host, port = env.get("KUBERNETES_SERVICE_HOST", ""), env.get("KUBERNETES_SERVICE_PORT", "")
        if not host or not port.isdigit():
            raise RuntimeError("KUBERNETES_SERVICE_HOST and KUBERNETES_SERVICE_PORT are not set: not in a pod")
        if ":" in host:
            host = f"[{host}]"
        account = Path(account)
        try:
            namespace = (account / "namespace").read_text(encoding="utf-8").strip()
        except OSError as error:
            raise RuntimeError(f"no service account in {account}: {error.strerror}") from None
        return cls(f"https://{host}:{port}", account / "token", account / "ca.crt", namespace)

    def _path(self, resource, name):
        return f"/api/v1/namespaces/{quote(self.namespace, safe='')}/{resource}/{quote(name, safe='')}"

    def _configmap_path(self, name):
        return self._path("configmaps", name)

    def get_secret(self, name):
        return self._request("GET", self._path("secrets", name))

    def replace_secret(self, secret):
        """PUT the Secret; with metadata.resourceVersion, Conflict when
        someone else changed it in between."""
        return self._request("PUT", self._path("secrets", secret["metadata"]["name"]), secret)

    def get_configmap(self, name):
        return self._request("GET", self._configmap_path(name))

    def replace_configmap(self, configmap):
        """PUT the ConfigMap. Its metadata.resourceVersion makes it fail with
        Conflict when someone else changed it in between."""
        return self._request("PUT", self._configmap_path(configmap["metadata"]["name"]), configmap)

    def _request(self, method, path, body=None):
        try:
            token = self.token_file.read_text(encoding="utf-8").strip()
        except OSError as error:
            raise KubernetesError(f"cannot read the service account token: {error.strerror}") from None
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(self.server + path, data=data, method=method)
        request.add_header("Authorization", f"Bearer {token}")
        request.add_header("Accept", "application/json")
        if data is not None:
            request.add_header("Content-Type", "application/json")
        try:
            with self.opener.open(request, timeout=self.timeout) as response:
                return json.loads(response.read())
        except urllib.error.HTTPError as error:
            message = _status_message(error)
            kind = Conflict if error.code == 409 else KubernetesError
            raise kind(f"{method} {path}: HTTP {error.code}: {message}", error.code) from None
        except (urllib.error.URLError, OSError) as error:
            reason = getattr(error, "reason", error)
            raise KubernetesError(f"{method} {path}: {reason}") from None
        except ValueError:
            raise KubernetesError(f"{method} {path}: the answer is not JSON") from None


def _status_message(error):
    """The message of the API's Status object, or the HTTP reason."""
    try:
        status = json.loads(error.read(65536))
        return str(status.get("message") or error.reason)
    except (ValueError, AttributeError, OSError):
        return str(error.reason)
