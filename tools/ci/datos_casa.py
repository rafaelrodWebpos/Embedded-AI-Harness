#!/usr/bin/env python3
"""Escáner de datos de la casa en lo que se sube (repo público; decisión del 12-dic-2026).

Revisa las líneas añadidas y los mensajes de commit de un rango de git y falla si hay:
  * una MAC real (solo vale el marcador XX:XX:XX:XX:XX:XX y el de ejemplo);
  * una IPv4 privada (10/8, 172.16/12, 192.168/16) o CGNAT (100.64/10) fuera del AP genérico del
    banco (192.168.4.0/24), de 127/8 y de las direcciones de red x.x.x.0;
  * un ID de nodo (<tipo>-<6 hex> o <tipo>_<6 hex>) que no sea un marcador (ddeeff, 000bf0, a1b2c3).
El nombre de la villa, el SSID y la dirección NO van aquí (escribirlos sería la fuga): los revisa
el paso del secreto NODO_DENYLIST de la CI. La salida da archivo, línea y tipo, nunca el valor.
Solo mira lo nuevo; el historial no se reescribe.

Uso:  python3 datos_casa.py <base>..<head>     (dos puntos)
      python3 datos_casa.py autoprueba         (negativos y positivos del propio escáner)
"""
import ipaddress
import re
import subprocess
import sys

MARCADORES_MAC = {":".join(["aa", "bb", "cc", "dd", "ee", "ff"])}   # armado al correr: el pre-push del fork veta toda MAC
# XX:XX:… no es hexadecimal: nunca coincide
MARCADORES_ID = {"ddeeff", "000bf0", "a1b2c3"}
PREFIJOS = "agua|clima|sauna|piscina|jacuzzi|tablero|gas|bomba|nodo|seguridad"
MAC = re.compile(r"(?<![0-9A-Fa-f:-])(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}(?![0-9A-Fa-f:-])")
IPV4 = re.compile(r"(?<![0-9.])(?:\d{1,3}\.){3}\d{1,3}(?![0-9]|\.\d)")
ID_NODO = re.compile(rf"(?<![0-9A-Za-z])(?:{PREFIJOS})[-_]([0-9a-fA-F]{{6}})(?![0-9A-Za-z])")
# Direcciones de ejemplo que ya usan las pruebas del fork (la prueba de egreso necesita rangos privados).
EJEMPLOS_IP = {"10.0.0.7", "10.0.0.8", "10.0.0.255", "10.1.2.3", "100.64.0.1", "172.20.0.5", "192.168.1.1"}
PRIVADAS = [ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10")]
PERMITIDAS = [ipaddress.ip_network(n) for n in ("192.168.4.0/24", "127.0.0.0/8")]


def _ip_de_la_casa(texto):
    try:
        ip = ipaddress.ip_address(texto)
    except ValueError:
        return False
    if texto in EJEMPLOS_IP or not any(ip in n for n in PRIVADAS) or any(ip in n for n in PERMITIDAS):
        return False
    return not texto.endswith(".0")


def hallazgos(linea):
    """Tipos de dato de la casa en una línea: 'MAC', 'IP' o 'ID de nodo'."""
    tipos = []
    if any(m.group(0).lower().replace("-", ":") not in MARCADORES_MAC for m in MAC.finditer(linea)):
        tipos.append("MAC")
    if any(_ip_de_la_casa(m.group(0)) for m in IPV4.finditer(linea)):
        tipos.append("IP")
    if any(m.group(1).lower() not in MARCADORES_ID for m in ID_NODO.finditer(linea)):
        tipos.append("ID de nodo")
    return tipos


def revisar_diff(diff):
    """Recorre un `git diff -U0` y devuelve [(archivo, línea, tipos)] de lo añadido."""
    salida, archivo, n = [], "?", 0
    for linea in diff.splitlines():
        if linea.startswith("+++ "):
            archivo = linea[6:] if linea.startswith("+++ b/") else linea[4:]
        elif linea.startswith("@@"):
            m = re.search(r"\+(\d+)", linea)
            n = int(m.group(1)) if m else 0
        elif linea.startswith("+"):
            t = hallazgos(linea[1:])
            if t:
                salida.append((archivo, n, t))
            n += 1
    return salida


def revisar_mensajes(mensajes):
    return [("(mensaje de commit)", i, t) for i, ln in enumerate(mensajes.splitlines(), 1)
            if (t := hallazgos(ln))]


def main(rango):
    def git(*a):
        return subprocess.run(["git", *a], check=True, capture_output=True, text=True,
                              errors="replace").stdout
    encontrados = revisar_diff(git("diff", "-U0", "--no-color", "--no-ext-diff", rango))
    encontrados += revisar_mensajes(git("log", "--format=%B", rango))
    for archivo, n, tipos in encontrados:
        print(f"::error file={archivo},line={n},title=Datos de la casa::{', '.join(tipos)} (valor oculto)")
    if encontrados:
        print(f"datos_casa: {len(encontrados)} línea(s) con datos de la casa en {rango}. Usa "
              "XX:XX:XX:XX:XX:XX, una IP de ejemplo (192.168.4.x) y un ID marcador (a1b2c3).")
        return 1
    print(f"datos_casa: sin MAC, IP privadas ni ID de nodo reales en lo añadido ({rango})")
    return 0


def autoprueba():
    """Los valores «reales» se arman al correr: escritos tal cual, el escáner se bloquearía a sí mismo."""
    mac = ":".join(["3c", "84", "27", "1a", "2b", "4d"])
    ips = [".".join(p) for p in (("192", "168", "68", "77"), ("10", "9", "8", "7"),
                                 ("172", "20", "1", "9"), ("100", "101", "2", "3"))]
    id_real = "agua-" + "9e" + "7f" + "13"
    malos = [mac, mac.replace(":", "-"), mac.upper(), *ips, id_real, id_real.replace("-", "_")]
    ej = ":".join(["AA", "BB", "CC", "DD", "EE", "FF"])
    buenos = [ej, ej.lower().replace(":", "-"), "XX:XX:XX:XX:XX:XX", "192.168.4.1", "127.0.0.1",
              "172.16.0.0", "10.0.0.0", "8.8.8.8", "10.1.2.3", "10.0.0.256", "1.2.3.4.5", "agua-xxxxxx", "agua-a1b2c3",
              "clima-ddeeff", "agua-000bf0", "sensor.agua_a1b2c3_presion", "abcdef12 deadbeef"]
    fallos = [f"debía fallar: {v[:4]}…" for v in malos if not hallazgos(f"x {v} y")]
    fallos += [f"debía pasar: {v}" for v in buenos if hallazgos(f"x {v} y")]
    diff = f"+++ b/a.txt\n@@ -0,0 +5,2 @@\n+ok 192.168.4.9\n+ip {ips[0]}\n"
    if revisar_diff(diff) != [("a.txt", 6, ["IP"])]:
        fallos.append("revisar_diff no dio archivo y línea")
    if revisar_mensajes(f"titulo\n\nmac {mac}\n") != [("(mensaje de commit)", 3, ["MAC"])]:
        fallos.append("revisar_mensajes no vio la MAC")
    for f in fallos:
        print("  ", f)
    print("datos_casa autoprueba:", "OK" if not fallos else f"{len(fallos)} fallo(s)")
    return 1 if fallos else 0


if __name__ == "__main__":
    if sys.argv[1:] == ["autoprueba"]:
        sys.exit(autoprueba())
    if len(sys.argv) != 2 or ".." not in sys.argv[1] or "..." in sys.argv[1]:
        sys.exit("uso: datos_casa.py <base>..<head> | autoprueba")
    sys.exit(main(sys.argv[1]))
