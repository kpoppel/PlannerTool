from pydantic import BaseModel, ConfigDict
from typing import Optional, Union
import logging
import os
import re
import base64
import threading
from uuid import UUID, uuid4
from contextlib import nullcontext
from planner_lib.storage import StorageBackend
from planner_lib.accounts.constants import AccountPermissions

logger = logging.getLogger(__name__)
_FERNET_LOCK = threading.Lock()
_FERNET_CACHE = None

# RFC-5321-lite: local-part@domain.tld — no spaces, at least one dot in domain.
_EMAIL_RE = re.compile(r'^[^@\s]+@[^@\s]+\.[^@\s]+$')

def _is_valid_email(email: str) -> bool:
    return bool(_EMAIL_RE.match(email))


# PAT validation: allow empty/None (preserve existing behaviour), but when
# a PAT value is supplied ensure it contains only printable, non-whitespace
# ASCII characters. This guards against newline/whitespace or exotic input
# that can later cause unexpected errors when the token is used.
_PAT_RE = re.compile(r'^[\x21-\x7E]+$')


def _is_valid_pat(pat: str) -> bool:
    if pat is None:
        return True
    # Empty string is used by the frontend to indicate "preserve existing PAT";
    # therefore treat empty string as valid here and let calling code handle
    # the preservation logic.
    if pat == '':
        return True
    # Disallow whitespace and require printable ASCII characters only.
    if not isinstance(pat, str):
        return False
    if not _PAT_RE.match(pat):
        return False
    # Reasonable length guard to avoid extremely long inputs
    return 1 <= len(pat) <= 512


def _get_fernet():
    """Return a Fernet instance keyed from PLANNER_SECRET_KEY env var.

    Raises RuntimeError when the env var is not set so misconfigured
    deployments fail loudly rather than silently storing plaintext credentials.
    """
    global _FERNET_CACHE
    with _FERNET_LOCK:
        key_material = os.environ.get('PLANNER_SECRET_KEY', '')
        if not key_material:
            _FERNET_CACHE = None
            raise RuntimeError(
                "PLANNER_SECRET_KEY environment variable is not set. "
                "Set it to a strong random string to enable PAT encryption at rest."
            )
        if _FERNET_CACHE is None or _FERNET_CACHE[0] != key_material:
            _FERNET_CACHE = (key_material, _derive_fernet(key_material))
        return _FERNET_CACHE[1]


def _derive_fernet(key_material: str):
    from cryptography.fernet import Fernet
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=32,
        # Fixed salt is acceptable here: key_material IS the high-entropy secret.
        salt=b'planner-tool-pat-v1',
        iterations=260_000,
    )
    derived = kdf.derive(key_material.encode())
    return Fernet(base64.urlsafe_b64encode(derived))


def _encrypt_pat(pat: str) -> str:
    """Encrypt a PAT string for storage."""
    return _get_fernet().encrypt(pat.encode()).decode()


def _decrypt_pat(encrypted: str) -> str:
    """Decrypt a stored PAT string.

    Raises ``cryptography.fernet.InvalidToken`` when the ciphertext is
    corrupted or was encrypted with a different key.  Callers that must
    not crash on bad data (e.g. session creation) should use
    ``_try_decrypt_pat`` instead.
    """
    return _get_fernet().decrypt(encrypted.encode()).decode()


def _try_decrypt_pat(encrypted: str) -> Optional[str]:
    """Decrypt a stored PAT string, returning None on any decryption failure.

    Handles ``InvalidToken`` (wrong key, truncated ciphertext, base64
    padding errors) gracefully so callers are never crashed by a corrupt
    or migrated PAT record.
    """
    try:
        return _decrypt_pat(encrypted)
    except Exception:
        # Covers cryptography.fernet.InvalidToken, binascii.Error (bad
        # padding), and any other decryption failure.  Log at WARNING so
        # the problem is visible without crashing the request.
        logger.warning(
            'Stored PAT could not be decrypted (corrupt record or key mismatch). '
            'The PAT will be treated as not set; the user must re-enter it.'
        )
        return None

class CredentialValidationError(ValueError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class AccountIdentityPayload(BaseModel):
    model_config = ConfigDict(extra='forbid')

    email: str


class AccountCredentialsPayload(AccountIdentityPayload):
    pat: Optional[str] = None


class AccountPayload(AccountCredentialsPayload):
    permissions: Optional[list[str]] = None
    account_id: Optional[str] = None

class AccountManager:
    """Manages account configuration using a StorageBackend for persistence. All account management must pass
       through this class to ensure consistent handling of PAT encryption and validation."""
    DEFAULT_NS = 'accounts'
    def __init__(self, storage: StorageBackend):
        self._storage = storage

    def requires_pat(self) -> bool:
        from planner_lib.backend.credential import PatCredentialPolicy

        if (self._storage.exists('config', 'authentication')
            and self._storage.load('config', 'authentication')['active'] == 'entra'):
            return False
        return PatCredentialPolicy.requires_credential(self._storage)

    def validate_pat(self, pat: str | None) -> str | None:
        from planner_lib.azure.AzureClient import AzureClient
        from planner_lib.backend.errors import BackendAuthError, classify_ado_exception

        if not pat:
            return 'pat_required'
        if not _is_valid_pat(pat):
            return 'pat_invalid'
        ado = self._storage.load('config', 'ado_config')
        if not ado['organization_url'].strip():
            return 'ado_organization_required'
        try:
            with AzureClient(ado['organization_url'], self._storage).connect_pat(pat) as client:
                client.get_projects()
        except Exception as error:
            classified = classify_ado_exception(error)
            if isinstance(classified, BackendAuthError):
                return 'pat_invalid'
            raise classified from error
        return None

    def pat_error(self, email: str) -> str | None:
        if not self.requires_pat():
            return None
        record = self._storage.load(self.DEFAULT_NS, email)
        if not record['pat']:
            return 'pat_required'
        if record.get('pat_invalid', False):
            return 'pat_invalid'
        return None

    def reject_pat(self, email: str, pat: str | None) -> None:
        if self.load(email)['pat'] != pat:
            return
        record = dict(self._storage.load(self.DEFAULT_NS, email))
        record['pat_invalid'] = True
        self._storage.save(self.DEFAULT_NS, email, record)

    def create_account(
        self,
        credentials: AccountCredentialsPayload,
        permissions: Optional[list[str]] = None,
    ) -> dict:
        """Create an account with an explicit initial permission set."""
        try:
            self._storage.load(self.DEFAULT_NS, credentials.email)
        except KeyError:
            pass
        else:
            raise ValueError(f'Account already exists: {credentials.email}')
        result = self._save_account(
            AccountPayload(
                email=credentials.email,
                pat=credentials.pat,
                permissions=list(permissions or []),
                account_id=str(uuid4()),
            )
        )
        if result['ok']:
            self._storage.save('account_auth', result['id'], {'enrolled': False})
        return result

    def update_credentials(self, credentials: AccountCredentialsPayload) -> dict:
        """Create or update credentials without changing existing permissions."""
        try:
            self._storage.load(self.DEFAULT_NS, credentials.email)
        except KeyError:
            return self.create_account(credentials)
        return self._save_account(
            AccountPayload(email=credentials.email, pat=credentials.pat)
        )

    def set_permissions(self, account_id: str, permissions: list[str]) -> None:
        """Replace permissions for an account selected by anonymous ID."""
        account = self.get_account_by_id(account_id)
        email = account['email']
        record = dict(self._storage.load(self.DEFAULT_NS, email))
        record['permissions'] = list(permissions)
        self._storage.save(self.DEFAULT_NS, email, record)
        logger.info('Updated account permissions for %s', email)

    def get_account_by_id(self, account_id: str) -> dict:
        """Resolve an account summary by its anonymous identifier."""
        try:
            if str(UUID(account_id)) != account_id:
                raise ValueError
        except (AttributeError, TypeError, ValueError) as error:
            raise KeyError(account_id) from error
        for email in self._storage.list_keys(self.DEFAULT_NS):
            record = self._storage.load(self.DEFAULT_NS, email)
            if record['account_id'] == account_id:
                return {
                    'id': account_id,
                    'email': email,
                    'permissions': list(record.get('permissions') or []),
                }
        raise KeyError(account_id)

    def list_accounts(self) -> list[dict]:
        """Return admin-safe account summaries without credentials."""
        accounts = []
        for email in self._storage.list_keys(self.DEFAULT_NS):
            record = self._storage.load(self.DEFAULT_NS, email)
            activity = (self._storage.load('account_activity', record['account_id'])
                        if self._storage.exists('account_activity', record['account_id']) else None)
            accounts.append({
                'id': record['account_id'],
                'email': email,
                'permissions': list(record.get('permissions') or []),
                'lastActive': activity['last_active'] if activity is not None else None,
            })
        return sorted(accounts, key=lambda account: account['email'])

    def list_user_profiles(self) -> list[dict]:
        """Return contact details without exposing internal identity keys."""
        links = {link['account_id']: link for key in self._storage.list_keys('external_identities')
                 for link in [self._storage.load('external_identities', key)]}
        profiles = []
        for account in self.list_accounts():
            account_id = account['id']
            if account_id in links:
                name, email = links[account_id]['name'], links[account_id]['email']
            else:
                name, email = account['email'], account['email']
                if email.endswith('@identity.invalid'):
                    name, email = 'Unknown user', ''
                if self._storage.exists('account_auth', account_id):
                    auth = self._storage.load('account_auth', account_id)
                    if auth['enrolled']:
                        name = auth['name']
            profiles.append({**account, 'name': name, 'email': email})
        return profiles

    def update_email(self, account_id: str, email: str) -> None:
        """Update contact email and, for enrolled accounts, their login key atomically."""
        if (not isinstance(email, str) or email != email.strip() or len(email) > 320
                or not _is_valid_email(email) or email.casefold().endswith('@identity.invalid')):
            raise ValueError('Invalid email address')
        with self._storage.transaction():
            account = self.get_account_by_id(account_id)
            for other in self.list_user_profiles():
                if other['id'] != account_id and other['email'].casefold() == email.casefold():
                    raise FileExistsError('Email address is already in use')
            for key in self._storage.list_keys(self.DEFAULT_NS):
                if key.casefold() == email.casefold() and key != account['email']:
                    raise FileExistsError('Email address is already in use')
            linked = False
            for key in self._storage.list_keys('external_identities'):
                link = self._storage.load('external_identities', key)
                if link['account_id'] == account_id:
                    linked = True
                    self._storage.save('external_identities', key, {**link, 'email': email})
            old_email = account['email']
            if (not old_email.endswith('@identity.invalid') or not linked) and old_email != email:
                record = self._storage.load(self.DEFAULT_NS, old_email)
                self._storage.save(self.DEFAULT_NS, email, {**record, 'email': email})
                self._storage.delete(self.DEFAULT_NS, old_email)

    def get_account_id(self, email: str) -> str:
        """Return the anonymous identifier for an internal login key."""
        return self._storage.load(self.DEFAULT_NS, email)['account_id']

    def delete_account(self, account_id: str) -> None:
        """Delete an account selected by anonymous ID."""
        cache = getattr(self._storage, '_cache', None)
        with cache.transact() if cache is not None else nullcontext():
            account = self.get_account_by_id(account_id)
            email = account['email']
            if (AccountPermissions.ADMIN in account['permissions']
                    and self.count_all_with_permission(AccountPermissions.ADMIN) == 1):
                raise ValueError('Cannot remove final admin')
            self._delete_user_data(account_id)
            for key in list(self._storage.list_keys('external_identities')):
                if self._storage.load('external_identities', key)['account_id'] == account_id:
                    self._storage.delete('external_identities', key)
            for namespace in ('auth_sessions',):
                for key in list(self._storage.list_keys(namespace)):
                    try:
                        record = self._storage.load(namespace, key)
                    except KeyError:
                        continue
                    if record['account_id'] == account_id:
                        self._storage.delete(namespace, key)
            if self._storage.exists('account_auth', account_id):
                self._storage.delete('account_auth', account_id)
            if self._storage.exists('release_acknowledgements', account_id):
                self._storage.delete('release_acknowledgements', account_id)
            if self._storage.exists('account_activity', account_id):
                self._storage.delete('account_activity', account_id)
            for key in list(self._storage.list_keys('auth_grants')):
                grant = self._storage.load('auth_grants', key)
                if grant['account_id'] == account_id:
                    grant['revoked'] = True
                    self._storage.save('auth_grants', key, grant)
            if self._storage.exists('system', 'legacy_email_claims'):
                claims = self._storage.load('system', 'legacy_email_claims')
                if account_id in claims['accounts']:
                    claims['accounts'].remove(account_id)
                    self._storage.save('system', 'legacy_email_claims', claims)
            self._storage.delete(self.DEFAULT_NS, email)
        logger.info('Deleted account %s', email)

    def merge_external_account(self, source_id: str, target_id: str) -> None:
        """Move a fresh external account into an existing account without changing its UUID."""
        from planner_lib.storage.user_store import UserDataStore

        with self._storage.transaction():
            source = self.get_account_by_id(source_id)
            self.get_account_by_id(target_id)
            if source_id == target_id or not source['email'].endswith('@identity.invalid'):
                raise ValueError('Only a fresh external account can be merged')
            for namespace, register_key in (('views', 'view_register'), ('scenarios', 'scenario_register')):
                store = UserDataStore(namespace, register_key, register_key + '.lock', self._storage)
                register = store.load_register()
                for key in list(self._storage.list_keys(namespace)):
                    if not key.startswith(source_id + '_'):
                        continue
                    destination = target_id + key[len(source_id):]
                    if self._storage.exists(namespace, destination) or destination in register:
                        raise ValueError('Account data collision prevents linking')
                    self._storage.save(namespace, destination, self._storage.load(namespace, key))
                    self._storage.delete(namespace, key)
                    if key in register:
                        metadata = register.pop(key)
                        register[destination] = {**metadata, 'user': target_id}
                store.save_register(register)
            self.delete_account(source_id)

    def _delete_user_data(self, account_id: str) -> None:
        from planner_lib.storage.user_store import UserDataStore
        for namespace, register in (('views', 'view_register'), ('scenarios', 'scenario_register')):
            UserDataStore(namespace, register, register + '.lock', self._storage).delete_items_for_user(account_id)

    def _save_account(self, config: AccountPayload) -> dict:
        """Persist a complete internal account representation."""
        if (config.pat and self._storage.exists('config', 'authentication')
            and self._storage.load('config', 'authentication')['active'] == 'entra'):
            raise ValueError('Deployment Entra policy forbids PAT creation or import')
        # load from file storage to not change the PAT if empty
        try:
            existing = self._storage.load(self.DEFAULT_NS, config.email)
        except KeyError:
            existing = None

        # Simple email verification
        if not _is_valid_email(config.email):
            return { 'ok': False, 'email': config.email }

        if self.requires_pat():
            pat = self.load(config.email)['pat'] if existing and config.pat == '' else config.pat
            error = self.validate_pat(pat)
            if error:
                return {'ok': False, 'email': config.email, 'error': error}

        # Validate PAT format when provided (but allow None/empty to preserve
        # existing PAT behaviour).
        if config.pat is not None and config.pat != '' and not _is_valid_pat(config.pat):
            return { 'ok': False, 'email': config.email, 'error': 'invalid_pat' }

        # Save configuration using the storage backend.
        # Preserve existing (encrypted) PAT when caller sends empty string.
        # Only encrypt when a new plaintext PAT is being set; when preserving
        # the existing PAT, copy the already-encrypted value directly.
        if existing and config.pat == '':
            # Preserve the stored (already-encrypted) PAT without re-encrypting.
            encrypted_pat = existing.get('pat')
        else:
            encrypted_pat = _encrypt_pat(config.pat) if config.pat else None
        if config.permissions is None and existing:
            permissions = list(existing.get('permissions') or [])
        else:
            permissions = list(config.permissions or [])
        account_id = existing['account_id'] if existing else config.account_id
        if account_id is None:
            raise ValueError(f'Account ID is required: {config.email}')
        payload = {
            'account_id': account_id,
            'email': config.email,
            'pat': encrypted_pat,
            'permissions': permissions,
        }
        self._storage.save(self.DEFAULT_NS, config.email, payload)

        logger.info('Saved account configuration for %s', config.email)
        return { 'ok': True, 'id': account_id, 'email': config.email }

    def load(self, key: str) -> dict:
        # Load configuration from the storage backend
        res = self._storage.load(self.DEFAULT_NS, key)
        pat = None
        if isinstance(res, dict) and res.get('pat'):
            # Decrypt the stored PAT.  Use the safe variant so a corrupted or
            # migrated ciphertext surfaces as "no PAT" instead of a 500 crash
            # that would lock the user (or admin) out of the interface.
            pat = _try_decrypt_pat(res['pat'])

        logger.debug('Loaded config for %s: pat_set=%s', key, pat is not None)
        return { 'ok': True, 'email': key, 'pat': pat }

    def has_permission(self, key: str, permission: str) -> bool:
        """Return True when the account for *key* has the specified permission."""
        try:
            record = self._storage.load(self.DEFAULT_NS, key)
            return permission in (record.get('permissions') or [])
        except (KeyError, Exception):
            return False
        
    def get_all_with_permission(self, permission: str) -> list:
        """Return a list of users that have the specified permission."""
        try:
            result = []
            for key in self._storage.list_keys(self.DEFAULT_NS):
                try:
                    record = self._storage.load(self.DEFAULT_NS, key)
                    if permission in (record.get('permissions') or []):
                        result.append(key)
                except Exception:
                    pass
            return result
        except Exception:
            return []
        
    def count_all_with_permission(self, permission: str) -> int:
        """Return the number of users that have the specified permission."""
        return len(self.get_all_with_permission(permission))
    
    def get_all_users(self) -> list:
        """Return a list of all user email keys."""
        try:
            return list(self._storage.list_keys('accounts'))
        except Exception:
            return []
        
    # ------------------------------------------------------------------
    # Bulk sync is reserved for restoring complete backup snapshots.
    # ------------------------------------------------------------------
    def sync_accounts_full(
        self,
        users: dict,
        admins: Union[list, dict],
    ) -> None:
        """Synchronize user and admin accounts to exactly the supplied sets.

        *users* is the complete ``{email: account_data}`` mapping from a backup;
        every account must contain a unique ID. *admins* is the subset that
        should have the ADMIN permission.

        Accounts no longer present in *users* are deleted.
        The ADMIN permission is added/removed from each account record to
        match the *admins* set exactly.
        """
        if not isinstance(users, dict):
            raise ValueError('Account restore requires records with Account IDs')

        validated_users = {}
        account_ids = set()
        for user_key, user_data in users.items():
            if not isinstance(user_data, dict):
                raise ValueError(f'Account record must be an object: {user_key}')
            record = dict(user_data)
            account_id = record.get('account_id')
            try:
                canonical_id = str(UUID(account_id))
            except (AttributeError, TypeError, ValueError) as error:
                raise ValueError(f'Account ID must be a canonical UUID: {user_key}') from error
            if canonical_id != account_id:
                raise ValueError(f'Account ID must be a canonical UUID: {user_key}')
            if account_id in account_ids:
                raise ValueError(f'Account ID must be unique: {account_id}')
            account_ids.add(account_id)
            validated_users[user_key] = record

        users = validated_users
        if isinstance(admins, list):
            admins_set = set(admins)
        else:
            admins_set = set(admins.keys())

        current_users = set(self._storage.list_keys('accounts') or [])
        incoming_users = set(users.keys())
        for user_key in current_users:
            current_id = self._storage.load('accounts', user_key)['account_id']
            if current_id not in account_ids:
                self._delete_user_data(current_id)

        # Add / update users — set permissions according to admin membership.
        for user_key, user_data in users.items():
            record = dict(user_data) if user_data else {'email': user_key}
            permissions = list(record.get('permissions') or [])
            if user_key in admins_set:
                if AccountPermissions.ADMIN not in permissions:
                    permissions.append(AccountPermissions.ADMIN)
            else:
                permissions = [p for p in permissions if p != AccountPermissions.ADMIN]
            record['permissions'] = permissions
            self._storage.save('accounts', user_key, record)

        # Remove accounts no longer in the incoming set.
        for user_key in current_users - incoming_users:
            try:
                self._storage.delete('accounts', user_key)
            except KeyError:
                pass