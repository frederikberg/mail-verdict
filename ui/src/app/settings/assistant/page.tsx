import { AssistantSettings } from "@/components/settings/categories/assistant";
import { SettingsShell } from "@/components/settings/settings-shell";

export default function AssistantSettingsRoute() {
  return (
    <SettingsShell area="settings" category="assistant">
      <AssistantSettings />
    </SettingsShell>
  );
}
