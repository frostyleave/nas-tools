"""
网络工具

获取容器所在网段，供 uvicorn 采信反向代理写入的转发头。
"""
import ipaddress
import os
import socket

import log


class NetworkUtils:

    @staticmethod
    def is_running_in_docker() -> bool:
        """
        判断当前进程是否运行在容器中
        """
        if os.path.exists('/.dockerenv') or os.environ.get('container'):
            return True
        try:
            with open('/proc/1/cgroup', 'r', encoding='utf-8') as file:
                cgroup = file.read()
        except OSError:
            return False
        return any(name in cgroup for name in ('docker', 'kubepods', 'containerd', 'lxc'))

    @staticmethod
    def get_local_networks() -> list:
        """
        获取本机所在网段（不是私网段的 IPv6 前缀同样纳入）
        """
        networks = []
        # IPv4：通过网卡地址与掩码计算，只取私网段
        try:
            import fcntl
            import struct

            def read_iface_addr(ifname: str, request: int) -> str:
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                    info = fcntl.ioctl(sock.fileno(), request,
                                       struct.pack('256s', ifname.encode('utf-8')[:15]))
                return socket.inet_ntoa(info[20:24])

            for _, ifname in socket.if_nameindex():
                if ifname == 'lo':
                    continue
                try:
                    addr = read_iface_addr(ifname, 0x8915)    # SIOCGIFADDR
                    mask = read_iface_addr(ifname, 0x891b)    # SIOCGIFNETMASK
                except OSError:
                    continue
                network = ipaddress.ip_network(f'{addr}/{mask}', strict=False)
                if not network.is_private or network.is_loopback or network.is_link_local:
                    continue
                networks.append(str(network))
        except Exception as err:
            log.debug(f'获取IPv4网段失败: {err!s}')
        # IPv6：从 /proc/net/if_inet6 读取地址与前缀长度，公网前缀的容器网络也需采信
        try:
            with open('/proc/net/if_inet6', 'r', encoding='utf-8') as file:
                for line in file:
                    fields = line.split()
                    if len(fields) < 6 or fields[5] == 'lo':
                        continue
                    addr = ':'.join(fields[0][i:i + 4] for i in range(0, 32, 4))
                    network = ipaddress.ip_network(f'{addr}/{int(fields[2], 16)}', strict=False)
                    if network.is_loopback or network.is_link_local:
                        continue
                    networks.append(str(network))
        except OSError as err:
            log.debug(f'获取IPv6网段失败: {err!s}')
        return list(dict.fromkeys(networks))

    @staticmethod
    def get_forwarded_allow_ips() -> str:
        """
        转发头信任地址：以 uvicorn 默认值为基础，容器环境追加所在网段
        """
        allow_ips = [item.strip() for item in
                     (os.environ.get('FORWARDED_ALLOW_IPS') or '127.0.0.1,::1').split(',')
                     if item.strip()]
        if NetworkUtils.is_running_in_docker():
            networks = NetworkUtils.get_local_networks()
            if networks:
                log.info(f'容器网段已加入转发头信任地址：{", ".join(networks)}')
            allow_ips.extend(networks)
        return ','.join(dict.fromkeys(allow_ips))
