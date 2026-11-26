import { Alert, Anchor, Badge, Button, Group, Paper, Stack, Text, Textarea } from "@mantine/core";
import { useEffect, useState } from "react";
import { getSessionLogin, startSessionLogin, useLoginSession, type SessionLoginEntry, type SessionLoginJob } from "../api/client";

interface Props {
  country: string;
  disabled?: boolean;
  onUse: (session: string, sessionLoginId: string, country: string) => void;
}

export function SessionLoginPanel({ country, disabled, onUse }: Props) {
  const [lines, setLines] = useState("");
  const [jobId, setJobId] = useState(() => typeof window === "undefined" ? "" : new URL(window.location.href).searchParams.getAll("login_job").join(","));
  const [job, setJob] = useState<SessionLoginJob | null>(null);
  const [busy, setBusy] = useState(false);
  const [usingId, setUsingId] = useState("");
  const [usedEmail, setUsedEmail] = useState("");
  const [error, setError] = useState("");

  useEffect(() => {
    if (!jobId) return;
    let stopped = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    async function poll() {
      try {
        const ids = [...new Set(jobId.split(",").map((id) => id.trim()).filter(Boolean))];
        if (!ids.length) throw new Error("重登任务编号为空");
        const jobs = await Promise.all(ids.map(getSessionLogin));
        if (stopped) return;
        const entries = new Map<string, SessionLoginEntry>();
        for (const item of jobs) {
          for (const entry of item.entries) entries.set(entry.email, { ...entry, job_id: item.id });
        }
        const latest = jobs[jobs.length - 1];
        const next: SessionLoginJob = { id: latest.id, country: latest.country,
          state: jobs.some((item) => item.state === "running") ? "running" : "completed", entries: [...entries.values()] };
        setJob(next);
        if (next.state === "running") timer = setTimeout(poll, 1500);
      } catch (err) {
        if (!stopped) setError(err instanceof Error ? err.message : "读取重登任务失败");
      }
    }
    void poll();
    return () => { stopped = true; if (timer) clearTimeout(timer); };
  }, [jobId]);

  async function start() {
    if (!country || !lines.trim() || busy || job?.state === "running") return;
    setBusy(true);
    setError("");
    setUsedEmail("");
    try {
      const next = await startSessionLogin(lines, country);
      setLines("");
      setJob(next);
      setJobId(next.id);
      const url = new URL(window.location.href);
      url.searchParams.set("login_job", next.id);
      window.history.replaceState(window.history.state, "", `${url.pathname}${url.search}${url.hash}`);
    } catch (err) {
      setError(err instanceof Error ? err.message : "重登失败");
    } finally {
      setBusy(false);
    }
  }

  return (
    <Paper withBorder p="md" radius="md">
      <Stack gap="sm">
        <Text fw={600}>账号密码＋2FA 重登</Text>
        <Text size="sm" c="dimmed">
          在 ChatGPT 网页输入邮箱后，若验证码页提供密码选项，选择用密码登录，再按提示输入密码和验证器生成的动态码。{" "}
          <Anchor href="https://chatgpt.com/auth/login" target="_blank" rel="noopener noreferrer">打开 ChatGPT 登录页</Anchor>
        </Text>
        <Textarea label="账号列表" description="每行三列：邮箱、密码、2FA 密钥；支持 Tab、空白或 ---- 分隔，每批最多 20 个。"
          placeholder="邮箱----密码----2FA密钥" value={lines}
          onChange={(event) => setLines(event.currentTarget.value)} minRows={3} maxRows={8} autosize
          autoComplete="off" spellCheck={false} disabled={disabled || busy || job?.state === "running"} />
        {!country && <Text size="sm" c="dimmed">先选择结账地区，再开始重登。</Text>}
        <Group>
          <Button type="button" variant="light" onClick={() => void start()} loading={busy}
            disabled={disabled || !country || !lines.trim() || job?.state === "running"}>重登并获取 session</Button>
          {job && <Text size="sm" c="dimmed">{job.country} · 成功 {job.entries.filter((entry) => entry.state === "succeeded").length}/{job.entries.length}</Text>}
        </Group>
        {error && <Alert color="red">{error}</Alert>}
        {job?.entries.map((entry) => (
          <Paper key={entry.id} withBorder p="sm" radius="sm">
            <Group justify="space-between" align="flex-start" wrap="wrap">
              <Stack gap={3} style={{ minWidth: 0, flex: 1 }}>
                <Text size="sm" fw={500} style={{ overflowWrap: "anywhere" }}>{entry.email}</Text>
                <Text size="xs" c={entry.state === "failed" ? "red" : "dimmed"}>{entry.message}</Text>
                {entry.fingerprint && <Text size="xs" c="dimmed">
                  {[entry.fingerprint.ua?.match(/Chrome\/(\d+)/)?.[0], entry.fingerprint.locale,
                    entry.fingerprint.timezone,
                    entry.fingerprint.screen_w && entry.fingerprint.screen_h
                      ? `${entry.fingerprint.screen_w}×${entry.fingerprint.screen_h}` : ""].filter(Boolean).join(" · ")}
                </Text>}
              </Stack>
              <Badge color={entry.state === "succeeded" ? "green" : entry.state === "failed" ? "red" : "blue"}>
                {{ queued: "排队", running: "重登中", succeeded: "成功", failed: "失败" }[entry.state]}
              </Badge>
              <Button type="button" size="xs" variant="light" disabled={disabled || !entry.session_ready}
                loading={usingId === entry.id} onClick={async () => {
                  setUsingId(entry.id);
                  setError("");
                  try {
                    const result = await useLoginSession(entry.job_id || jobId, entry.id);
                    onUse(result.session, result.session_login_id, result.country);
                    setUsedEmail(entry.email);
                  } catch (err) {
                    setError(err instanceof Error ? err.message : "读取 session 失败");
                  } finally { setUsingId(""); }
                }}>使用此 session</Button>
            </Group>
          </Paper>
        ))}
        {usedEmail && <Text size="sm" c="green">已填入 {usedEmail} 的 session，可继续创建结账。</Text>}
      </Stack>
    </Paper>
  );
}
