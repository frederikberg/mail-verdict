import { SecuritySettings } from "@/components/settings/categories/security";
import { SettingsShell } from "@/components/settings/settings-shell";

export default function SecurityRoute() {
  return (
    <SettingsShell area="settings" category="security">
      <SecuritySettings />
    </SettingsShell>
  );
}
