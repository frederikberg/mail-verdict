import { SecretsPage } from "@/components/settings/security/secrets-page";
import { SettingsShell } from "@/components/settings/settings-shell";

export default function SecretsRoute() {
  return (
    <SettingsShell area="settings" category="security">
      <SecretsPage />
    </SettingsShell>
  );
}
