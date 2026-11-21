import { Button, Stack, Textarea } from "@mantine/core";
import { useState } from "react";
import { SessionLoginPanel } from "./SessionLoginPanel";

interface Props {
  value: string;
  onChange: (value: string) => void;
  disabled?: boolean;
  country?: string;
  onLoginSession?: (session: string, sessionLoginId: string, country: string) => void;
}

export function SessionField({ value, onChange, disabled, country = "", onLoginSession }: Props) {
  const [showLogin, setShowLogin] = useState(() => typeof window !== "undefined" && new URL(window.location.href).searchParams.has("login_job"));
  return (
    <Stack gap="sm">
      <Button type="button" variant="subtle" size="sm" onClick={() => setShowLogin(!showLogin)} disabled={disabled}>
        {showLogin ? "收起账号重登" : "使用账号密码＋2FA 获取 session"}
      </Button>
      {showLogin && <SessionLoginPanel country={country} disabled={disabled}
        onUse={(session, id, region) => onLoginSession ? onLoginSession(session, id, region) : onChange(session)} />}
    <Textarea
      label="ChatGPT session"
      description="粘贴完整 session JSON，或通过上方账号重登自动填入 token、cookies 和本次登录的指纹。"
      placeholder='{"accessToken": "…"}'
      autosize
      minRows={4}
      maxRows={10}
      value={value}
      onChange={(event) => onChange(event.currentTarget.value)}
      disabled={disabled}
      styles={{ input: { fontFamily: "ui-monospace, SFMono-Regular, Menlo, monospace", fontSize: 12 } }}
    />
    </Stack>
  );
}
