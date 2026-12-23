import ipaddress
from pathlib import Path
import runpy
import socket
import tempfile
import unittest
from unittest.mock import patch


CONFIG = Path(__file__).with_name('cloudflare')
HELPER = CONFIG / 'typebot-monitor-cf'
GROUP = 'system.slice/typebot-monitor.service'


class CloudflareTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.group = Path(directory.name) / 'cgroup'
        self.group.write_text(f'0::/{GROUP}\n')
        self.state = Path(directory.name) / 'addresses'
        self.run = self.enterContext(patch('subprocess.run'))
        self.resolve = self.enterContext(patch('socket.getaddrinfo'))

    def invoke(self, action):
        paths = {
            '/proc/self/cgroup': self.group,
            '/run/typebot-monitor-cf/addresses': self.state,
        }
        with patch('pathlib.Path', side_effect=paths.__getitem__), patch('sys.argv', [str(HELPER), action]):
            return runpy.run_path(str(HELPER))

    def test_only_resolved_cloudflare_ips_are_allowed_during_the_probe(self):
        def answer(ip):
            return (socket.AF_INET, socket.SOCK_STREAM, 6, '', (ip, 443))

        self.resolve.side_effect = [
            [answer('104.16.0.9'), answer('192.0.2.1')],
            [answer('104.16.0.9'), answer('127.0.0.1'), answer('104.16.0.10')],
        ]
        self.invoke('start')
        self.assertEqual(self.state.read_text().splitlines(), ['104.16.0.9', '104.16.0.10'])
        self.invoke('stop')
        self.assertFalse(self.state.exists())
        self.assertEqual([call.args[0] for call in self.resolve.call_args_list],
                         ['chat.jomashop.com', 'typebot-admin.jomashop.com'])
        self.assertEqual(self.run.call_count, 4)
        for call, action, address in zip(self.run.call_args_list, ['-I', '-I', '-D', '-D'],
                                         ['104.16.0.9', '104.16.0.10'] * 2):
            self.assertEqual(call.args[0], [
                'iptables', '-w', '5', action, 'OUTPUT', '-o', 'eth+', '-p', 'tcp',
                '-d', address, '--dport', '443', '-m', 'cgroup', '--path', GROUP, '-j', 'ACCEPT',
            ])
            self.assertTrue(call.kwargs['check'])

    def test_outside_monitor_service_cannot_change_firewall(self):
        self.group.write_text('0::/system.slice/other.service\n')
        with self.assertRaises(SystemExit):
            self.invoke('start')
        self.run.assert_not_called()
        self.resolve.assert_not_called()

    def test_dns_failure_does_not_open_egress(self):
        self.resolve.side_effect = socket.gaierror()
        self.invoke('start')
        self.invoke('stop')
        self.run.assert_not_called()

    def test_caddy_and_monitor_agree_on_trusted_networks(self):
        caddy = (CONFIG / 'Caddyfile').read_text()

        def networks(prefix):
            line = next(line.strip() for line in caddy.splitlines() if line.strip().startswith(prefix))
            return {ipaddress.ip_network(cidr) for cidr in line.removeprefix(prefix).split()}

        trusted = networks('trusted_proxies static ')
        self.assertEqual(trusted, networks('@direct not remote_ip '))
        self.assertEqual({net for net in trusted if net.version == 4}, set(self.invoke('stop')['ranges']))
        self.assertTrue(any(net.version == 6 for net in trusted))
        self.assertTrue(all(net.is_global for net in trusted))
        self.assertIn('respond @direct 403', caddy)
        self.assertIn('client_ip_headers CF-Connecting-IP', caddy)
        self.assertIn('header_up X-Forwarded-For {client_ip}', caddy)
        self.assertEqual(caddy.count('import typebot_tls'), 2)
        self.assertEqual(caddy.count('import typebot_headers'), 2)
