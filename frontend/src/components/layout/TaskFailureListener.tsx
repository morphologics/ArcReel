import { AssetSheetBatchNotifications } from "./AssetSheetBatchNotifications";
import { useRenderReadyToasts } from "@/hooks/useRenderReadyToasts";
import { useTaskFailureNotifications } from "@/hooks/useTaskFailureNotifications";

interface TaskFailureListenerProps {
  projectName?: string | null;
}

export function TaskFailureListener({ projectName }: TaskFailureListenerProps) {
  useTaskFailureNotifications(projectName);
  useRenderReadyToasts(projectName);
  return <AssetSheetBatchNotifications projectName={projectName} />;
}
