"""Network / HTTPS configuration and self-signed certificate generation."""
import datetime
import ipaddress
import json
import os
import socket
import ssl

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

DEFAULTS = {
    "allow_remote": False,   # False: 127.0.0.1 only. True: listen on all interfaces (HTTPS forced)
    "port": 5050,
    "https": False,          # only meaningful when allow_remote is False; forced True otherwise
    "cert_file": "",         # optional custom certificate (PEM). Blank = auto self-signed
    "key_file": "",
}


def load(path):
    cfg = dict(DEFAULTS)
    try:
        with open(path) as f:
            data = json.load(f)
        if isinstance(data, dict):
            cfg.update({k: data[k] for k in DEFAULTS if k in data})
    except (OSError, ValueError):
        pass
    return cfg


def validate(data):
    """Return a cleaned config dict or raise ValueError."""
    cfg = dict(DEFAULTS)
    cfg["allow_remote"] = bool(data.get("allow_remote"))
    try:
        cfg["port"] = int(data.get("port"))
    except (TypeError, ValueError):
        raise ValueError("Port must be a number")
    if not 1024 <= cfg["port"] <= 65535:
        raise ValueError("Port must be between 1024 and 65535")
    cfg["https"] = True if cfg["allow_remote"] else bool(data.get("https"))
    cfg["cert_file"] = str(data.get("cert_file", "")).strip()
    cfg["key_file"] = str(data.get("key_file", "")).strip()
    if bool(cfg["cert_file"]) != bool(cfg["key_file"]):
        raise ValueError("Provide both a certificate file and a key file, or neither")
    for p in (cfg["cert_file"], cfg["key_file"]):
        if p and not os.path.isfile(p):
            raise ValueError(f"File not found: {p}")
    return cfg


def save(path, cfg):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(cfg, f, indent=2)
    os.replace(tmp, path)


def _local_ips():
    ips = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except OSError:
        pass
    return ips


def ensure_self_signed(tls_dir):
    """Create (once) a self-signed ECDSA cert valid for this host. Returns (cert_path, key_path)."""
    os.makedirs(tls_dir, exist_ok=True)
    cert_path, key_path = os.path.join(tls_dir, "server.crt"), os.path.join(tls_dir, "server.key")
    if os.path.exists(cert_path) and os.path.exists(key_path):
        # regenerate if it expires within 30 days
        try:
            with open(cert_path, "rb") as f:
                cert = x509.load_pem_x509_certificate(f.read())
            if cert.not_valid_after > datetime.datetime.utcnow() + datetime.timedelta(days=30):
                return cert_path, key_path
        except ValueError:
            pass

    host = socket.gethostname()
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, host or "localhost"),
                      x509.NameAttribute(NameOID.ORGANIZATION_NAME, "ITVR Backups (self-signed)")])
    sans = [x509.DNSName("localhost"), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
    if host:
        sans.append(x509.DNSName(host))
    for ip in sorted(_local_ips()):
        sans.append(x509.IPAddress(ipaddress.ip_address(ip)))
    now = datetime.datetime.utcnow()
    cert = (
        x509.CertificateBuilder()
        .subject_name(name).issuer_name(name).public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=825))
        .add_extension(x509.SubjectAlternativeName(sans), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                  serialization.NoEncryption()))
    with open(cert_path, "wb") as f:
        f.write(cert.public_bytes(serialization.Encoding.PEM))
    return cert_path, key_path


# ---- uploaded (custom) certificates
MAX_PEM_BYTES = 200 * 1024
CUSTOM_CERT, CUSTOM_KEY = "custom.crt", "custom.key"


def _pub_der(public_key):
    return public_key.public_bytes(serialization.Encoding.DER,
                                   serialization.PublicFormat.SubjectPublicKeyInfo)


def _cn(name):
    attrs = name.get_attributes_for_oid(NameOID.COMMON_NAME)
    return attrs[0].value if attrs else name.rfc4514_string()


def inspect_cert(path):
    """Summary of the first certificate in a PEM file, or None if unreadable."""
    try:
        with open(path, "rb") as f:
            cert = x509.load_pem_x509_certificates(f.read())[0]
    except (OSError, ValueError, IndexError):
        return None
    try:
        san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        names = san.get_values_for_type(x509.DNSName) + [str(i) for i in san.get_values_for_type(x509.IPAddress)]
    except x509.ExtensionNotFound:
        names = []
    expires = cert.not_valid_after
    return {
        "subject": _cn(cert.subject), "issuer": _cn(cert.issuer),
        "expires": expires.strftime("%Y-%m-%d"), "expires_iso": expires.isoformat(), "names": names,
        "expired": expires < datetime.datetime.utcnow(),
        "self_signed": cert.issuer == cert.subject,
    }


def cert_fingerprint(path):
    try:
        with open(path, "rb") as f:
            return _sha256_hex(f.read())
    except OSError:
        return None


def _sha256_hex(data):
    h = hashes.Hash(hashes.SHA256())
    h.update(data)
    return h.finalize().hex()


class PassphraseRequired(ValueError):
    """The uploaded private key is encrypted and no (or a wrong) passphrase was given."""


def install_custom_cert(tls_dir, cert_bytes, key_bytes=None, passphrase=None):
    """Validate and store an uploaded certificate (+key). Returns (cert_path, key_path).

    `key_bytes` may be omitted when `cert_bytes` is a bundle that also contains the private key.
    Raises ValueError with a user-readable message on any problem. Nothing is written unless
    every check passes.
    """
    for blob in (cert_bytes, key_bytes or b""):
        if len(blob) > MAX_PEM_BYTES:
            raise ValueError("File is too large to be a certificate or key")
    try:
        certs = x509.load_pem_x509_certificates(cert_bytes)
    except ValueError:
        raise ValueError("The certificate file is not valid PEM (expected -----BEGIN CERTIFICATE-----)")
    if not certs:
        raise ValueError("No certificate found in the file")
    key_source = key_bytes if key_bytes else cert_bytes
    if b"PRIVATE KEY" not in key_source:
        raise ValueError("No private key found. Upload the key file too, or a PEM bundle that contains it.")
    encrypted = b"ENCRYPTED" in key_source
    pw = passphrase.encode("utf-8") if (encrypted and passphrase) else None
    if encrypted and pw is None:
        raise PassphraseRequired("This private key is passphrase-protected. Enter its passphrase and upload again.")
    try:
        key = serialization.load_pem_private_key(key_source, password=pw)
    except (ValueError, TypeError):
        if encrypted:
            raise PassphraseRequired("Incorrect passphrase, or the key file is damaged.")
        raise ValueError("The private key could not be read. Use a PEM key (BEGIN PRIVATE KEY / RSA PRIVATE KEY).")

    # put the certificate that matches the key first (servers expect leaf first), keep the rest as chain
    want = _pub_der(key.public_key())
    leaf = next((c for c in certs if _pub_der(c.public_key()) == want), None)
    if leaf is None:
        raise ValueError("The private key does not match the certificate")
    ordered = [leaf] + [c for c in certs if c is not leaf]
    if leaf.not_valid_after < datetime.datetime.utcnow():
        raise ValueError(f"The certificate expired on {leaf.not_valid_after:%Y-%m-%d}")

    cert_pem = b"".join(c.public_bytes(serialization.Encoding.PEM) for c in ordered)
    key_pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption())

    os.makedirs(tls_dir, exist_ok=True)
    cert_path, key_path = os.path.join(tls_dir, CUSTOM_CERT), os.path.join(tls_dir, CUSTOM_KEY)
    tmp_c, tmp_k = cert_path + ".new", key_path + ".new"
    try:
        with open(tmp_c, "wb") as f:
            f.write(cert_pem)
        fd = os.open(tmp_k, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(key_pem)
        ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(tmp_c, tmp_k)  # final sanity check
        os.replace(tmp_k, key_path)
        os.replace(tmp_c, cert_path)
    except ssl.SSLError as e:
        raise ValueError(f"The server could not load this certificate: {e}")
    finally:
        for p in (tmp_c, tmp_k):
            if os.path.exists(p):
                os.remove(p)
    return cert_path, key_path


def remove_custom_cert(tls_dir):
    for n in (CUSTOM_CERT, CUSTOM_KEY):
        try:
            os.remove(os.path.join(tls_dir, n))
        except FileNotFoundError:
            pass
