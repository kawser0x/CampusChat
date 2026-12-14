"""Discover active IPv4 Wi-Fi adapters on Windows."""

import ctypes
import ipaddress
import os
import socket
from dataclasses import dataclass


@dataclass(frozen=True)
class Adapter:
    name: str
    address: ipaddress.IPv4Interface

    def __str__(self):
        return f"{self.name}  ({self.address})"


def wifi_adapters():
    """List active Windows 802.11 adapters and their usable IPv4 addresses."""
    if os.name != "nt":
        return []
    from ctypes import wintypes

    class SocketAddress(ctypes.Structure):
        _fields_ = [("pointer", ctypes.c_void_p), ("length", ctypes.c_int)]

    class Unicast(ctypes.Structure):
        pass

    Unicast._fields_ = [
        ("alignment", ctypes.c_uint64), ("next", ctypes.POINTER(Unicast)),
        ("address", SocketAddress), ("prefix_origin", ctypes.c_int),
        ("suffix_origin", ctypes.c_int), ("dad_state", ctypes.c_int),
        ("valid", wintypes.ULONG), ("preferred", wintypes.ULONG),
        ("lease", wintypes.ULONG), ("prefix", ctypes.c_ubyte),
    ]

    class AdapterAddresses(ctypes.Structure):
        pass

    AdapterAddresses._fields_ = [
        ("alignment", ctypes.c_uint64), ("next", ctypes.POINTER(AdapterAddresses)),
        ("system_name", ctypes.c_char_p), ("unicast", ctypes.POINTER(Unicast)),
        ("anycast", ctypes.c_void_p), ("multicast", ctypes.c_void_p), ("dns", ctypes.c_void_p),
        ("suffix", ctypes.c_wchar_p), ("description", ctypes.c_wchar_p), ("name", ctypes.c_wchar_p),
        ("hardware_address", ctypes.c_ubyte * 8), ("hardware_length", wintypes.ULONG),
        ("flags", wintypes.ULONG), ("mtu", wintypes.ULONG),
        ("interface_type", wintypes.ULONG), ("oper_status", ctypes.c_int),
    ]

    get_addresses = ctypes.WinDLL("iphlpapi").GetAdaptersAddresses
    get_addresses.argtypes = (
        wintypes.ULONG, wintypes.ULONG, ctypes.c_void_p, ctypes.POINTER(AdapterAddresses),
        ctypes.POINTER(wintypes.ULONG),
    )
    get_addresses.restype = wintypes.ULONG
    size = wintypes.ULONG(15_000)
    for _ in range(3):
        buffer = ctypes.create_string_buffer(size.value)
        first = ctypes.cast(buffer, ctypes.POINTER(AdapterAddresses))
        result = get_addresses(socket.AF_INET, 0x000E, None, first, ctypes.byref(size))
        if result != 111:  # ERROR_BUFFER_OVERFLOW, retry with the required size.
            break
    if result == 232:  # ERROR_NO_DATA
        return []
    if result:
        raise ctypes.WinError(result)

    adapters = []
    current = first
    while current:
        adapter = current.contents
        current = adapter.next
        if adapter.interface_type != 71 or adapter.oper_status != 1:  # Wi-Fi and operationally up.
            continue
        next_address = adapter.unicast
        while next_address:
            item = next_address.contents
            next_address = item.next
            if item.address.length != 16 or item.dad_state != 4 or not 1 <= item.prefix <= 30:
                continue
            ip = socket.inet_ntoa(ctypes.string_at(item.address.pointer + 4, 4))
            adapters.append(Adapter(adapter.name, ipaddress.IPv4Interface(f"{ip}/{item.prefix}")))
    return adapters
