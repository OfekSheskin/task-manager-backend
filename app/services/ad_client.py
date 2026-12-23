"""Creates the Windows (Active Directory) account of a new app user.

The backend asks the domain controller to run a short PowerShell script over
WinRM, the same commands an admin would type there by hand.
"""
import base64
import re

import winrm

from app.core.config import settings

# AD allows up to 20 characters. Only safe characters, because the name goes into a PowerShell script
USERNAME_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,19}")

# prints one word that tells how it went: OK / EXISTS / WEAK / ERROR
CREATE_USER_SCRIPT = """
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$name = '{username}'
$created = $false
try {{
    if (Get-ADObject -LDAPFilter "(sAMAccountName=$name)") {{ 'EXISTS'; exit }}
    $plain = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{password_b64}'))
    $password = ConvertTo-SecureString $plain -AsPlainText -Force
    $created = $true
    New-ADUser -Name $name -SamAccountName $name -UserPrincipalName "$name@{dns_domain}" -AccountPassword $password -Enabled $true
    Add-ADGroupMember -Identity '{group}' -Members $name
    'OK'
}} catch {{
    $problem = $_.Exception
    # a failed New-ADUser can leave a half-made disabled account behind
    if ($created) {{ try {{ Remove-ADUser -Identity $name -Confirm:$false }} catch {{ }} }}
    if ($problem.GetType().Name -eq 'ADPasswordComplexityException') {{ 'WEAK' }} else {{ 'ERROR ' + $problem.Message }}
}}
"""


class AdError(Exception):
    pass


class AdRejected(AdError):
    """The user can fix this one: a taken name, a bad name or a weak password."""


def create_ad_user(username: str, password: str, session: winrm.Session | None = None) -> None:
    if not settings.ad_enabled:
        return
    if not USERNAME_PATTERN.fullmatch(username):
        raise AdRejected("username must be up to 20 characters: english letters, digits, - or _")

    script = CREATE_USER_SCRIPT.format(
        username=username,
        password_b64=base64.b64encode(password.encode()).decode(),  # base64, so quotes in a password can't break the script
        dns_domain=settings.ad_dns_domain,
        group=settings.ad_group,
    )
    try:
        session = session or winrm.Session(
            settings.ad_host,
            auth=(f"{settings.ontap_domain}\\{settings.ad_user}", settings.ad_password),
            transport="ntlm",  # ntlm also encrypts the messages
        )
        result = session.run_ps(script)
    except Exception as e:  # winrm and requests each raise their own error types
        raise AdError(f"can't reach the domain controller at {settings.ad_host}: {e}") from e

    answer = result.std_out.decode(errors="replace").strip()
    if answer == "OK":
        return
    if answer == "EXISTS":
        raise AdRejected("Username already exists in the Windows domain")
    if answer == "WEAK":
        raise AdRejected("password is too weak for Windows: mix upper case, lower case, digits or symbols, without the username")
    raise AdError(answer or result.std_err.decode(errors="replace").strip() or "no answer from the domain controller")
