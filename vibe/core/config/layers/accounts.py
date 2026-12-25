from __future__ import annotations

import os

from vibe.core.accounts import KEY_VARIABLES, account_configuration
from vibe.core.config.fingerprint import create_dict_fingerprint
from vibe.core.config.layer import ConfigLayer, RawConfig
from vibe.core.config.types import LayerConfigSnapshot
from vibe.utils.session_environment import current_session_environment


class AccountsLayer(ConfigLayer[RawConfig]):
    """The providers and models of the accounts made with ``/login``.

    Just above the built-in defaults, so the user's own ``[[models]]`` and
    ``[[providers]]`` of the same name win. Read again at each reload.
    """

    NAME = "accounts"
    # Other Vibe processes, and the refresh of the model lists, write the file.
    shared_store = True

    def __init__(self) -> None:
        super().__init__(name=self.NAME)
        # Taken here: another client's request may make this one read again. ``None``
        # is the process's own environment, which can change.
        environment = current_session_environment()
        self._keys = (
            None
            if environment is None
            else {
                name: environment.vars[name]
                for name in KEY_VARIABLES.values()
                if name in environment.vars
            }
        )

    async def _check_trust(self) -> bool:
        return True

    async def _build_config_snapshot(self) -> LayerConfigSnapshot:
        data = account_configuration(os.environ if self._keys is None else self._keys)
        return LayerConfigSnapshot(data=data, fingerprint=create_dict_fingerprint(data))

    async def _save_to_store(self, _next_config: RawConfig) -> str:
        raise NotImplementedError("AccountsLayer is read-only")
