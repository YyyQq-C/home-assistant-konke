"""离线验证 HA 配置流程的公钥确认和错误分流。"""
import importlib.util
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import patch

import paramiko


class FlowBase:
    """提供配置流程离线测试所需的 HA 入口，并记录字段建议值。"""

    def __init_subclass__(cls, domain, **kwargs):
        """接收 HA 注册配置流程时传入的域名。"""
        super().__init_subclass__(**kwargs)

    async def async_set_unique_id(self, unique_id):
        """保存配置流程的唯一标识。"""
        self.unique_id = unique_id

    def _abort_if_unique_id_configured(self):
        """离线测试没有已配置的设备。"""

    def add_suggested_values_to_schema(self, schema, suggested_values):
        """记录传给 HA 表单的建议值。"""
        self.suggested_values = suggested_values.copy()
        return schema

    def async_show_form(self, **kwargs):
        """返回表单信息以便断言步骤、字段及错误。"""
        return {'type': 'form', **kwargs}

    def async_create_entry(self, **kwargs):
        """返回创建配置项的结果。"""
        return {'type': 'create_entry', **kwargs}

    def async_abort(self, **kwargs):
        """返回中止原因。"""
        return {'type': 'abort', **kwargs}


class Hass:
    """以协程方式执行模拟的 HA 后台任务。"""

    async def async_add_executor_job(self, target, *args):
        """执行测试提供的阻塞任务替身。"""
        return target(*args)


def load_flow():
    """隔离 HA 入口替身，同时加载真实配置流程与 Paramiko 客户端。"""
    root = Path(__file__).resolve().parents[1] / 'custom_components/konke_local'
    package = ModuleType('konke_flow_test')
    package.__path__ = [str(root)]
    package.DOMAIN = 'konke_local'
    entries = ModuleType('homeassistant.config_entries')
    entries.ConfigFlow = FlowBase
    helpers = ModuleType('homeassistant.helpers')
    helpers.selector = SimpleNamespace(TextSelector=lambda config: str,
                                       TextSelectorConfig=lambda **kwargs: kwargs,
                                       TextSelectorType=SimpleNamespace(PASSWORD='password'))
    modules = {'konke_flow_test': package, 'homeassistant': ModuleType('homeassistant'),
               'homeassistant.config_entries': entries, 'homeassistant.helpers': helpers}
    spec = importlib.util.spec_from_file_location('konke_flow_test.config_flow', root / 'config_flow.py')
    flow = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, modules):
        spec.loader.exec_module(flow)
    return flow


module = load_flow()


class ConfigFlowTests(unittest.IsolatedAsyncioTestCase):
    """验证发现、明确确认、失败重试及旧 YAML 导入。"""

    def setUp(self):
        """创建独立的配置流程和示例输入。"""
        self.flow = module.KonkeConfigFlow()
        self.flow.hass = Hass()
        self.connection = {'host': 'gateway.example.invalid', 'port': 2222,
                           'username': 'example', 'password': 'example-only'}
        self.key = 'ssh-rsa ZmFrZQ=='
        self.fingerprint = 'SHA256:example-fingerprint'

    async def test_discovery_requires_confirm_before_login(self):
        """仅确认后使用当前目标的公钥登录并保存完整配置。"""
        initial = await self.flow.async_step_user()
        self.assertEqual({marker.schema for marker in initial['data_schema'].schema}, set(self.connection))
        with patch.object(module.KonkeClient, 'discover_host_key', return_value=(self.key, self.fingerprint)) as discover, \
                patch.object(module, 'KonkeClient', wraps=module.KonkeClient) as client:
            # 公钥发现通过静态方法进行，不应提前创建持有 SSH 密码的连接客户端。
            confirm = await self.flow.async_step_user(self.connection)
            self.assertEqual(confirm['step_id'], 'confirm_host_key')
            self.assertEqual(confirm['description_placeholders']['fingerprint'], self.fingerprint)
            self.assertEqual(confirm['description_placeholders']['host'], self.connection['host'])
            self.assertEqual(confirm['description_placeholders']['port'], '2222')
            discover.assert_called_once_with(self.connection['host'], 2222)
            client.assert_not_called()
            rejected = await self.flow.async_step_confirm_host_key({'confirm': False})
            self.assertEqual(rejected['errors'], {'confirm': 'confirm_host_key'})
            client.assert_not_called()
            client.return_value.snapshot.return_value = {'ac_1': {}}
            result = await self.flow.async_step_confirm_host_key({'confirm': True})
            expected = dict(self.connection, host_key=self.key)
            client.assert_called_once_with(expected)
            client.return_value.snapshot.assert_called_once_with()
            client.return_value.close.assert_called_once_with()
            self.assertEqual(result['type'], 'create_entry')
            self.assertEqual(result['data'], expected)

    async def test_discovery_failure_preserves_form_values(self):
        """SSH 端口不可达时保留输入并显示网络错误。"""
        with patch.object(module.KonkeClient, 'discover_host_key', side_effect=OSError('Connection refused')), \
                self.assertLogs(module.LOGGER, level='ERROR'):
            result = await self.flow.async_step_user(self.connection)
        self.assertEqual(result['step_id'], 'user')
        self.assertEqual(result['errors'], {'base': 'cannot_connect'})
        self.assertEqual(self.flow.suggested_values, self.connection)

    async def test_distinct_validation_errors_and_retry(self):
        """各失败阶段显示匹配的错误，重试必须重新核对目标公钥。"""
        for error, expected in [
            (paramiko.AuthenticationException('Authentication failed'), 'invalid_auth'),
            (module.KonkeHostKeyError('Host key changed'), 'host_key_mismatch'),
            (module.KonkeDatabaseError('Query failed'), 'database_error'),
            (paramiko.ssh_exception.IncompatiblePeer('No matching key exchange'), 'ssh_protocol_error'),
            (TimeoutError('Connection timed out'), 'cannot_connect'),
            (RuntimeError('Unexpected error'), 'unknown'),
            (None, 'no_supported_devices'),
        ]:
            with self.subTest(error=expected), patch.object(module, 'KonkeClient') as client:
                client.discover_host_key.return_value = (self.key, self.fingerprint)
                client.return_value.snapshot.side_effect = error
                client.return_value.snapshot.return_value = {}
                await self.flow.async_step_user(self.connection)
                with self.assertLogs(module.LOGGER, level='WARNING'):
                    result = await self.flow.async_step_confirm_host_key({'confirm': True})
                self.assertEqual(result['step_id'], 'user')
                self.assertEqual(result['errors'], {'base': expected})
                self.assertEqual(self.flow.suggested_values, self.connection)
                self.assertIsNone(self.flow._discovered_key)
                client.return_value.close.assert_called_once_with()
                changed = dict(self.connection, host='other.example.invalid')
                client.discover_host_key.return_value = ('ssh-rsa b3RoZXI=', 'SHA256:other')
                retry = await self.flow.async_step_user(changed)
                self.assertEqual(retry['step_id'], 'confirm_host_key')
                self.assertEqual(retry['description_placeholders']['fingerprint'], 'SHA256:other')
                client.return_value.snapshot.assert_called_once_with()

    async def test_yaml_import_uses_preverified_key(self):
        """已有 YAML 导入路径继续使用管理员提供的固定公钥。"""
        data = dict(self.connection, host_key=self.key)
        with patch.object(module, 'KonkeClient') as client:
            client.return_value.snapshot.return_value = {'ac_1': {}}
            result = await self.flow.async_step_import(data)
            client.discover_host_key.assert_not_called()
            client.assert_called_once_with(data)
            self.assertEqual(result['data'], data)
            client.return_value.snapshot.side_effect = paramiko.AuthenticationException('Authentication failed')
            with self.assertLogs(module.LOGGER, level='ERROR'):
                result = await self.flow.async_step_import(data)
            self.assertEqual(result, {'type': 'abort', 'reason': 'invalid_auth'})


if __name__ == '__main__':
    unittest.main()
