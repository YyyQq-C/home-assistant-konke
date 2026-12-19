"""通过 HA 配置流程校验 SSH 连接与设备清单。"""
import logging
import paramiko
import voluptuous as vol
from homeassistant.config_entries import ConfigFlow
from homeassistant.helpers import selector
from . import DOMAIN
from .client import KonkeClient, KonkeDatabaseError, KonkeHostKeyError

LOGGER = logging.getLogger(__name__)


class KonkeConfigFlow(ConfigFlow, domain=DOMAIN):
    """创建控客 SSH 配置项并固定主机公钥。"""
    VERSION = 1

    def __init__(self):
        """保存当前配置流程中的连接参数和待核对公钥。"""
        super().__init__()
        self._connection_data = {}
        self._discovered_key = None

    @staticmethod
    def _error_code(error):
        """按失败阶段返回对应的 HA 翻译标识。"""
        if isinstance(error, paramiko.AuthenticationException):
            return 'invalid_auth'
        if isinstance(error, (KonkeHostKeyError, paramiko.BadHostKeyException)):
            return 'host_key_mismatch'
        if isinstance(error, KonkeDatabaseError):
            return 'database_error'
        if isinstance(error, (OSError, paramiko.ssh_exception.NoValidConnectionsError)):
            return 'cannot_connect'
        if isinstance(error, (paramiko.SSHException, EOFError)):
            return 'ssh_protocol_error'
        return 'unknown'

    async def _async_validate(self, data):
        """使用已确认公钥登录并只读检查设备清单，验证期间不控制设备。"""
        client = KonkeClient(data)
        try:
            devices = await self.hass.async_add_executor_job(client.snapshot)
            if not devices:
                LOGGER.warning('No supported Konke devices found')
                return 'no_supported_devices'
        except Exception as error:
            LOGGER.exception('Konke configuration validation failed')
            return self._error_code(error)
        finally:
            await self.hass.async_add_executor_job(client.close)
        return None

    async def async_step_import(self, user_input):
        """沿用管理员预先核对的 YAML 公钥进行导入。"""
        await self.async_set_unique_id(user_input['host'])
        self._abort_if_unique_id_configured()
        error = await self._async_validate(user_input)
        if error:
            return self.async_abort(reason=error)
        return self.async_create_entry(title='控客空调、地暖、新风', data=user_input)

    async def async_step_user(self, user_input=None):
        """获取用户指定网关的 SSH 公钥，等待用户核对后再登录。"""
        if user_input is not None:
            self._connection_data = dict(user_input)
            self._connection_data['host'] = user_input['host'].strip()
            self._discovered_key = None
            if not self._connection_data['host']:
                return self._show_user_form({'host': 'invalid_host'})
            await self.async_set_unique_id(self._connection_data['host'])
            self._abort_if_unique_id_configured()
            try:
                self._discovered_key = await self.hass.async_add_executor_job(
                    KonkeClient.discover_host_key, self._connection_data['host'], user_input['port'])
            except Exception as error:
                LOGGER.exception('Konke SSH host key discovery failed')
                return self._show_user_form({'base': self._error_code(error)})
            return await self.async_step_confirm_host_key()
        return self._show_user_form({})

    def _show_user_form(self, errors):
        """在重试时保留当前流程的连接参数和密码。"""
        schema = vol.Schema({vol.Required('host'): vol.All(str, vol.Length(min=1)),
                             vol.Required('port', default=22): vol.All(int, vol.Range(min=1, max=65535)),
                             vol.Required('username', default='root'): str,
                             vol.Required('password'): selector.TextSelector(
                                 selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD))})
        return self.async_show_form(step_id='user', errors=errors, last_step=False,
                                    data_schema=self.add_suggested_values_to_schema(schema, self._connection_data))

    async def async_step_confirm_host_key(self, user_input=None):
        """展示目标的公钥指纹，仅在用户明确核对后使用该公钥认证。"""
        if self._discovered_key is None:
            return self._show_user_form({})
        host_key, fingerprint = self._discovered_key
        errors = {}
        if user_input is not None:
            if user_input['confirm']:
                self._abort_if_unique_id_configured()
                data = dict(self._connection_data, host_key=host_key)
                error = await self._async_validate(data)
                if error:
                    self._discovered_key = None
                    return self._show_user_form({'base': error})
                return self.async_create_entry(title='控客空调、地暖、新风', data=data)
            errors['confirm'] = 'confirm_host_key'
        return self.async_show_form(
            step_id='confirm_host_key', errors=errors, last_step=True,
            data_schema=vol.Schema({vol.Required('confirm', default=False): bool}),
            description_placeholders={
                'host': self._connection_data['host'], 'port': str(self._connection_data['port']),
                'key_type': host_key.split()[0], 'fingerprint': fingerprint})
