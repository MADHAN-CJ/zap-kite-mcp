"use client";

import { ArrowRightLeftIcon, RadarIcon } from "lucide-react";
import Link from "next/link";
import { useState } from "react";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { mutateWatch, type WatchAction, type WatchSummary } from "@/lib/client/api";
import { type TradeForm, tradeFormFor, tradePath } from "@/lib/client/kite-publisher";
import { cn } from "@/lib/utils";
import { watchSource } from "@/lib/watch-source";

const STATUS_STYLE: Record<string, string> = {
  ARMED: "bg-positive-surface text-positive",
  PAUSED: "bg-select text-warning",
  ERROR: "bg-negative-surface text-negative",
  EXPIRED: "bg-surface text-muted-foreground",
  CANCELLED: "bg-surface text-muted-foreground",
};

const timeAgo = (iso: string | null): string | null => {
  if (!iso) return null;
  const mins = Math.round((Date.now() - new Date(iso).getTime()) / 60000);
  if (mins < 1) return "just now";
  if (mins < 60) return `${mins}m ago`;
  if (mins < 48 * 60) return `${Math.round(mins / 60)}h ago`;
  return `${Math.round(mins / 1440)}d ago`;
};

const statusLabel = (w: WatchSummary): string => {
  if (w.status === "ARMED") return "watching";
  if (w.status === "PAUSED" && w.pausedBy === "broker") return "paused · session";
  return w.status.toLowerCase();
};

const when = (iso: string) =>
  new Date(iso).toLocaleString("en-IN", {
    day: "2-digit",
    month: "short",
    hour: "2-digit",
    minute: "2-digit",
    timeZone: "Asia/Kolkata",
  });

export function WatchCard({
  watch,
  onChanged,
  onTrade,
}: {
  readonly watch: WatchSummary;
  readonly onChanged: (updated: WatchSummary) => void;
  readonly onTrade: (form: TradeForm) => void;
}) {
  const [busy, setBusy] = useState<WatchAction | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [confirmCancelOpen, setConfirmCancelOpen] = useState(false);

  const act = async (action: WatchAction) => {
    setBusy(action);
    setError(null);
    try {
      onChanged(await mutateWatch(watch.id, action));
    } catch (e) {
      setError(e instanceof Error ? e.message : "Action failed.");
    } finally {
      setBusy(null);
    }
  };

  const live = watch.status === "ARMED" || watch.status === "PAUSED" || watch.status === "ERROR";
  const checked = timeAgo(watch.lastCheckedAt);
  const alerted = timeAgo(watch.lastAlertAt);
  const reason =
    watch.status === "ERROR" || watch.pausedBy === "broker" ? watch.statusReason : null;
  const trade = tradeFormFor(watch.symbol, watch.market);
  const source = watchSource(watch.channel);

  return (
    <div className="flex flex-col gap-2 rounded-2xl border bg-card p-4">
      <div className="flex items-center gap-2">
        <RadarIcon className="size-4 shrink-0 text-muted-foreground" />
        <span className="min-w-0 flex-1 truncate font-medium text-lg">
          {watch.symbol}{" "}
          <span className="font-normal text-muted-foreground">
            · {watch.market} · every {watch.checkEveryMinutes} min
          </span>
        </span>
        <span
          className={cn(
            "rounded-full px-3 py-1 font-medium text-sm",
            STATUS_STYLE[watch.status] ?? "bg-surface",
          )}
        >
          {statusLabel(watch)}
        </span>
      </div>
      <p className="text-muted-foreground">{watch.label}</p>
      <p className="text-muted-foreground text-sm">
        Data source: <span className="text-foreground">{source.name}</span>
        {source.timing ? ` (${source.timing})` : ""}
      </p>
      {reason ? <p className="text-negative text-sm">{reason}</p> : null}
      <p className="font-mono text-[14px] text-muted-foreground">
        {checked ? `checked ${checked}` : "not checked yet"}
        {watch.lastValue !== null ? ` · value ${watch.lastValue}` : ""}
        {watch.lastDetail ? ` · ${watch.lastDetail}` : ""}
        {alerted ? ` · alerted ${watch.alertCount}× (last ${alerted})` : ""}
        {` · expires ${new Date(watch.expiresAt).toLocaleDateString("en-IN", { day: "2-digit", month: "short" })}`}
      </p>
      {watch.recentAlerts.length > 0 ? (
        <ul className="text-muted-foreground text-sm">
          {watch.recentAlerts.map((a) => (
            <li key={a.at}>
              ⚡ {when(a.at)}
              {a.value !== null ? ` · ${a.value}` : ""}
            </li>
          ))}
        </ul>
      ) : null}
      {error ? <p className="text-negative text-sm">{error}</p> : null}
      <div className="flex flex-wrap items-center gap-2">
        <Button asChild size="xs" variant="outline">
          <Link
            href={tradePath(trade)}
            onClick={(e) => {
              e.preventDefault();
              onTrade(trade);
            }}
            scroll={false}
          >
            <ArrowRightLeftIcon /> Trade on Kite
          </Link>
        </Button>
        {live ? (
          <>
            {watch.status === "ARMED" ? (
              <Button
                disabled={busy !== null}
                onClick={() => void act("pause")}
                size="xs"
                variant="secondary"
              >
                {busy === "pause" ? "Pausing…" : "Pause"}
              </Button>
            ) : (
              <Button
                disabled={busy !== null}
                onClick={() => void act("resume")}
                size="xs"
                variant="secondary"
              >
                {busy === "resume" ? "Resuming…" : "Resume"}
              </Button>
            )}
            <Button
              disabled={busy !== null}
              onClick={() => setConfirmCancelOpen(true)}
              size="xs"
              variant="destructive"
            >
              {busy === "cancel" ? "Cancelling…" : "Cancel"}
            </Button>
          </>
        ) : null}
      </div>

      <Dialog onOpenChange={setConfirmCancelOpen} open={confirmCancelOpen}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>Cancel this watcher</DialogTitle>
            <DialogDescription>
              Stop watching {watch.symbol} ({watch.label})? A cancelled watcher cannot be restarted;
              ask your AI assistant for a new one.
            </DialogDescription>
          </DialogHeader>
          <div className="flex justify-end gap-2">
            <Button
              onClick={() => setConfirmCancelOpen(false)}
              size="sm"
              type="button"
              variant="ghost"
            >
              Keep watching
            </Button>
            <Button
              onClick={() => {
                setConfirmCancelOpen(false);
                void act("cancel");
              }}
              size="sm"
              type="button"
              variant="destructive"
            >
              Cancel watcher
            </Button>
          </div>
        </DialogContent>
      </Dialog>
    </div>
  );
}
