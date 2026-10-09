"use client";

import { Bell } from "lucide-react";
import { useEffect, useRef, useState } from "react";

import type { ExecutionApproval } from "@/features/chat/api";

const PERMISSION_CHANGED = "ndt-notification-permission";
type Permission =
  | NotificationPermission
  | "loading"
  | "insecure"
  | "unsupported";

function permissionState(): Permission {
  if (!window.isSecureContext) return "insecure";
  if (!("Notification" in window)) return "unsupported";
  return Notification.permission;
}

export function NotificationPermissionButton({
  className,
}: {
  className?: string;
}) {
  const [permission, setPermission] = useState<Permission>("loading");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  useEffect(() => {
    const update = () => setPermission(permissionState());
    update();
    window.addEventListener("focus", update);
    return () => window.removeEventListener("focus", update);
  }, []);
  const label = {
    loading: "后台提醒",
    insecure: "后台提醒需 HTTPS",
    unsupported: "浏览器不支持后台提醒",
    default: "开启后台提醒",
    granted: "后台提醒已允许",
    denied: "后台提醒已被阻止",
  }[permission];

  async function enable() {
    setError("");
    if (permission === "denied") {
      setError("请在浏览器的网站设置中允许通知。");
      return;
    }
    setBusy(true);
    try {
      setPermission(await Notification.requestPermission());
      window.dispatchEvent(new Event(PERMISSION_CHANGED));
    } catch {
      setError("无法开启后台提醒，请检查浏览器的网站通知设置。");
    } finally {
      setBusy(false);
    }
  }

  return (
    <>
      <button
        type="button"
        className={className}
        title={label}
        aria-label={label}
        disabled={busy || !["default", "denied"].includes(permission)}
        onClick={() => void enable()}
      >
        <Bell size={19} />
        <span>{busy ? "正在申请…" : label}</span>
      </button>
      {error && <p role="alert">{error}</p>}
    </>
  );
}

export function useApprovalNotification(
  approval: ExecutionApproval,
  onOpen: () => void,
) {
  const open = useRef(onOpen);
  open.current = onOpen;
  useEffect(() => {
    if (approval.state !== "pending") return;
    let notification: Notification | undefined;
    let sent = false;
    function update() {
      if (document.visibilityState === "visible" && document.hasFocus()) {
        notification?.close();
        return;
      }
      if (sent || permissionState() !== "granted") return;
      try {
        notification = new Notification("智能体等待你的确认", {
          body: "任务已暂停，请返回对话选择下一步。",
          tag: `ndt-approval:${approval.approval_id}:${approval.revision}`,
          requireInteraction: true,
        });
        notification.onclick = () => {
          window.focus();
          open.current();
          notification?.close();
        };
        sent = true;
      } catch {
        // The page's approval card remains available if the browser rejects notifications.
      }
    }
    update();
    document.addEventListener("visibilitychange", update);
    window.addEventListener("blur", update);
    window.addEventListener("focus", update);
    window.addEventListener(PERMISSION_CHANGED, update);
    return () => {
      document.removeEventListener("visibilitychange", update);
      window.removeEventListener("blur", update);
      window.removeEventListener("focus", update);
      window.removeEventListener(PERMISSION_CHANGED, update);
      notification?.close();
    };
  }, [approval.approval_id, approval.revision, approval.state]);
}
