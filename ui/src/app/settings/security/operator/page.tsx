import { OperatorViewPage } from "@/components/settings/security/operator-view";
import { SettingsShell } from "@/components/settings/settings-shell";

export default function OperatorViewRoute() {
  return (
    <SettingsShell area="settings" category="security">
      <OperatorViewPage />
    </SettingsShell>
  );
}
