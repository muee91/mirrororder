import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type CSSProperties,
  type MutableRefObject,
  type ReactNode,
  type RefObject,
} from "react";
import type { HostConnection, ReviewAngle, ReviewTakeGroup } from "../../api/host";
import type { CastAlbumRole } from "../../api/production";
import { cameraPresentation } from "../media/cameraPresentation";
import { canPreviewReviewPlayback } from "../media/mediaPlaybackProjection";
import { classifyPlaybackFailure, type PlaybackFailure } from "../media/playbackFailure";
import type { ProductionSelectionContext } from "../production/productionNavigation";
import { AuditEvidencePanel } from "../material-script/AuditEvidencePanel";
import { CandidateEvidence } from "../material-script/CandidateEvidence";
import type { TakeRoleTag } from "./scriptRoles";

export interface ScriptPreviewDockHandle {
  togglePlay: () => void;
  selectSlot: (slotIndex: number) => void;
}

interface CameraSlot {
  key: string;
  cameraKey: string;
  label: string;
  tone: string;
  angles: ReviewAngle[];
}

const aspectByMediaKey = new Map<string, number>();
let lastMeasuredAspect: number | undefined;

function mediaAspectKey(angle: ReviewAngle | null): string {
  if (!angle) return "";
  return angle.media_id || angle.clip_id;
}

function clamp(value: number, min: number, max: number): number {
  return Math.max(min, Math.min(max, value));
}

function formatSec(seconds: number): string {
  const safe = Math.max(0, Number.isFinite(seconds) ? seconds : 0);
  const mins = Math.floor(safe / 60);
  const secs = safe - mins * 60;
  return mins > 0 ? `${mins}:${secs.toFixed(1).padStart(4, "0")}` : `${secs.toFixed(1)}s`;
}

function angleTimelineBounds(angle: ReviewAngle, takeStart: number): { tStart: number; tEnd: number; sStart: number; sEnd: number } {
  const sStart = angle.playback?.source_start ?? angle.source_start ?? 0;
  const dur = Math.max(0.05, angle.duration || 0.05);
  const tStart = Number.isFinite(angle.timeline_start) ? angle.timeline_start : takeStart;
  const tEnd = Number.isFinite(angle.timeline_end) && angle.timeline_end > tStart ? angle.timeline_end : tStart + dur;
  const rawSEnd = angle.playback?.source_end ?? angle.source_end;
  const sEnd = rawSEnd != null && rawSEnd > sStart ? rawSEnd : sStart + (tEnd - tStart);
  return { tStart, tEnd, sStart, sEnd };
}

function buildCameraSlots(angles: ReviewAngle[], takeStart: number): CameraSlot[] {
  const slots: CameraSlot[] = [];
  for (const angle of angles) {
    const cam = cameraPresentation(angle.camera);
    const key = (angle.camera || angle.clip_id || "").trim().toLowerCase();
    const bounds = angleTimelineBounds(angle, takeStart);
    const existing = slots.find((slot) => {
      if (slot.cameraKey !== key) return false;
      return !slot.angles.some((other) => {
        const ob = angleTimelineBounds(other, takeStart);
        return Math.min(bounds.tEnd, ob.tEnd) - Math.max(bounds.tStart, ob.tStart) > 0.25;
      });
    });
    if (existing) {
      existing.angles.push(angle);
    } else {
      slots.push({
        key: `${key}:${slots.length}`,
        cameraKey: key,
        label: cam.label,
        tone: cam.tone,
        angles: [angle],
      });
    }
  }
  return slots;
}

function resolveSlotAngleAt(
  slot: CameraSlot,
  timelineTime: number,
  takeStart: number,
): { angle: ReviewAngle; coverage: "active" | "before" | "after"; wantedSourceTime: number; sStart: number; sEnd: number } {
  const sorted = [...slot.angles].sort((a, b) => angleTimelineBounds(a, takeStart).tStart - angleTimelineBounds(b, takeStart).tStart);
  for (const angle of sorted) {
    const { tStart, tEnd, sStart, sEnd } = angleTimelineBounds(angle, takeStart);
    if (timelineTime >= tStart - 0.04 && timelineTime <= tEnd + 0.04) {
      const wanted = clamp(sStart + (timelineTime - tStart), sStart, sEnd);
      return { angle, coverage: "active", wantedSourceTime: wanted, sStart, sEnd };
    }
  }
  const first = sorted[0];
  const firstBounds = angleTimelineBounds(first, takeStart);
  if (timelineTime < firstBounds.tStart) {
    return { angle: first, coverage: "before", wantedSourceTime: firstBounds.sStart, sStart: firstBounds.sStart, sEnd: firstBounds.sEnd };
  }
  for (let i = 0; i < sorted.length - 1; i += 1) {
    const curBounds = angleTimelineBounds(sorted[i], takeStart);
    const nextBounds = angleTimelineBounds(sorted[i + 1], takeStart);
    if (timelineTime > curBounds.tEnd && timelineTime < nextBounds.tStart) {
      return { angle: sorted[i + 1], coverage: "before", wantedSourceTime: nextBounds.sStart, sStart: nextBounds.sStart, sEnd: nextBounds.sEnd };
    }
  }
  const last = sorted[sorted.length - 1];
  const lastBounds = angleTimelineBounds(last, takeStart);
  return {
    angle: last,
    coverage: "after",
    wantedSourceTime: Math.max(lastBounds.sStart, lastBounds.sEnd - 0.05),
    sStart: lastBounds.sStart,
    sEnd: lastBounds.sEnd,
  };
}

function takePlaybackBounds(
  angle: ReviewAngle | null,
  projectId: string,
  groupId?: string,
  focus?: ProductionSelectionContext,
) {
  const sourceIn = angle?.playback?.source_start ?? angle?.source_start ?? 0;
  const sourceOut = angle?.playback?.source_end ?? angle?.source_end;
  const range = focus?.projectId === projectId && focus.groupId === groupId
    && (!focus.clipId || focus.clipId === angle?.clip_id)
    && (!focus.mediaId || focus.mediaId === angle?.media_id) ? focus.sourceRange : undefined;
  const offset = range?.basis === "take" ? sourceIn : 0;
  const requested = range ? range.start + offset : sourceIn;
  const start = requested >= sourceIn && (sourceOut == null || requested < sourceOut) ? requested : sourceIn;
  return { sourceIn, sourceOut, start };
}

interface ScriptPreviewDockProps {
  baseUrl?: string;
  connection: HostConnection;
  projectId: string;
  take: ReviewTakeGroup | null;
  selectedClipId: string | null;
  playbackFocus?: ProductionSelectionContext;
  listIndex: number;
  listCount: number;
  collapsed: boolean;
  onToggleCollapsed: () => void;
  expandedVideo: boolean;
  onToggleExpandedVideo: () => void;
  autoPlayOnStep: boolean;
  onToggleAutoPlayOnStep: () => void;
  autoPlayNonce: number;
  isSegmentMode?: boolean;
  auditionAutoAdvance?: boolean;
  onToggleAuditionAutoAdvance?: () => void;
  onAuditionStepNext?: () => void;
  videoRef: RefObject<HTMLVideoElement | null>;
  playbackControlRef?: MutableRefObject<ScriptPreviewDockHandle | null>;
  isExcluded: boolean;
  isMappedToSelectedBlock: boolean;
  canPlaceOnSelectedBlock: boolean;
  placeLabel: string;
  canClearPlacement: boolean;
  saving: boolean;
  displayLabel: string;
  slateLinkage?: ReactNode;
  actionDialogue?: ReactNode;
  assignmentDecision?: ReactNode;
  roles?: TakeRoleTag[];
  clipRoles?: (clipId: string) => TakeRoleTag[];
  scriptCharacters?: string[];
  castAlbumRoles?: CastAlbumRole[];
  hasAnyProjectIdentities?: boolean;
  identityTaskState?: "idle" | "submitting" | "submitted" | "error";
  onConfirmIdentity?: (
    identityId: string,
    label: string,
    roleName: string,
    disposition?: "active" | "extra" | "ignored",
  ) => Promise<void>;
  onAddToCastAlbum?: (roleName: string, sourceIdentityId: string, actorName?: string) => Promise<void>;
  onOpenIdentity?: () => void;
  onRunIdentityIndex?: () => void;
  onRefreshIdentities?: () => void;
  onSelectClip: (clipId: string) => void;
  onPrev: () => void;
  onNext: () => void;
  onPlace: () => void;
  onExclude: () => void;
  onRestore: () => void;
  onClearPlacement: () => void;
  onOpenReview?: () => void;
  onOpenSlate?: () => void;
}

export function ScriptPreviewDock({
  baseUrl = "",
  connection,
  projectId,
  take,
  selectedClipId,
  playbackFocus,
  listIndex,
  listCount,
  collapsed,
  onToggleCollapsed,
  expandedVideo,
  onToggleExpandedVideo,
  autoPlayOnStep,
  onToggleAutoPlayOnStep,
  autoPlayNonce,
  isSegmentMode = false,
  auditionAutoAdvance = false,
  onToggleAuditionAutoAdvance,
  onAuditionStepNext,
  videoRef,
  playbackControlRef,
  isExcluded,
  isMappedToSelectedBlock,
  canPlaceOnSelectedBlock,
  placeLabel,
  canClearPlacement,
  saving,
  displayLabel,
  slateLinkage,
  actionDialogue,
  assignmentDecision,
  roles = [],
  clipRoles,
  scriptCharacters = [],
  castAlbumRoles = [],
  hasAnyProjectIdentities = false,
  identityTaskState = "idle",
  onConfirmIdentity,
  onAddToCastAlbum,
  onOpenIdentity,
  onRunIdentityIndex,
  onRefreshIdentities,
  onSelectClip,
  onPrev,
  onNext,
  onPlace,
  onExclude,
  onRestore,
  onClearPlacement,
  onOpenReview,
  onOpenSlate,
}: ScriptPreviewDockProps) {
  const angles = take?.angles ?? [];
  const angle = angles.find((item) => item.clip_id === selectedClipId) ?? angles[0] ?? null;
  const { sourceIn, sourceOut, start } = takePlaybackBounds(angle, projectId, take?.group_id, playbackFocus);

  const takeStart = useMemo(() => {
    if (!take) return 0;
    if (Number.isFinite(take.start)) return take.start;
    if (!angles.length) return 0;
    return Math.min(...angles.map((a) => (Number.isFinite(a.timeline_start) ? a.timeline_start : 0)));
  }, [angles, take]);

  const takeDuration = useMemo(() => {
    if (!take) return 0.1;
    if (take.duration > 0) return take.duration;
    if (!angles.length) return 0.1;
    return Math.max(0.1, ...angles.map((a) => (Number.isFinite(a.timeline_end) ? a.timeline_end - takeStart : a.duration || 0.1)));
  }, [angles, take, takeStart]);

  const cameraSlots = useMemo(() => buildCameraSlots(angles, takeStart), [angles, takeStart]);
  const [multicamEnabled, setMulticamEnabled] = useState(true);
  const isMulticam = multicamEnabled && cameraSlots.length >= 2;

  const [playing, setPlaying] = useState(false);
  const [playhead, setPlayhead] = useState(0);
  const playheadRef = useRef(0);
  const videoMapRef = useRef<Map<string, HTMLVideoElement>>(new Map());
  const [, setAspectTick] = useState(0);
  const [playbackFailed, setPlaybackFailed] = useState(false);
  const [playbackRetry, setPlaybackRetry] = useState(0);
  const [failureDetail, setFailureDetail] = useState<PlaybackFailure | null>(null);
  const [editingRoleKey, setEditingRoleKey] = useState<string | null>(null);
  const [roleDraft, setRoleDraft] = useState("");
  const [roleSaving, setRoleSaving] = useState(false);
  const [alsoAddToAlbum, setAlsoAddToAlbum] = useState(true);
  const [failedPortraits, setFailedPortraits] = useState<Record<string, boolean>>({});
  const lastAutoPlayedNonceRef = useRef(0);

  const identityPortraitSrc = useCallback(
    (identityId: string) => {
      if (!baseUrl || !identityId) return "";
      return `${baseUrl.replace(/\/+$/, "")}/api/v1/projects/${encodeURIComponent(projectId)}/identities/${encodeURIComponent(identityId)}/portrait`;
    },
    [baseUrl, projectId],
  );

  const albumPhotoSrc = useCallback(
    (photoId: string) => {
      if (!baseUrl || !photoId) return "";
      return `${baseUrl.replace(/\/+$/, "")}/api/v1/projects/${encodeURIComponent(projectId)}/cast-album/photos/${encodeURIComponent(photoId)}`;
    },
    [baseUrl, projectId],
  );

  const mediaUrlForAngle = useCallback(
    (target: ReviewAngle | null) => (target
      ? (typeof connection.mediaUrl === "function" ? connection.mediaUrl(projectId, target.clip_id) : (target.playback?.url ?? ""))
      : ""),
    [connection, projectId],
  );
  const playbackUrl = useMemo(() => mediaUrlForAngle(angle), [angle, mediaUrlForAngle]);

  useEffect(() => {
    setPlaybackFailed(false);
    setFailureDetail(null);
  }, [playbackUrl, playbackRetry]);

  useEffect(() => {
    playheadRef.current = 0;
    setPlayhead(0);
    if (autoPlayOnStep && autoPlayNonce > 0 && lastAutoPlayedNonceRef.current !== autoPlayNonce) {
      lastAutoPlayedNonceRef.current = autoPlayNonce;
      setPlaying(true);
    } else {
      setPlaying(false);
    }
  }, [take?.group_id, autoPlayNonce, autoPlayOnStep]);

  const recordVideoAspect = useCallback((targetAngle: ReviewAngle, video: HTMLVideoElement) => {
    if (video.videoWidth > 0 && video.videoHeight > 0) {
      const ratio = clamp(video.videoWidth / video.videoHeight, 0.45, 2.4);
      const key = mediaAspectKey(targetAngle);
      const changed = key ? aspectByMediaKey.get(key) !== ratio : lastMeasuredAspect !== ratio;
      if (key) aspectByMediaKey.set(key, ratio);
      lastMeasuredAspect = ratio;
      if (changed) setAspectTick((t) => t + 1);
    }
  }, []);

  const primaryRatio = (angle ? aspectByMediaKey.get(mediaAspectKey(angle)) : undefined) ?? lastMeasuredAspect;
  const isPortrait = primaryRatio !== undefined && primaryRatio < 0.92;
  const effectiveRatio = primaryRatio ?? (16 / 9);

  // Toggle play/pause for Spacebar & transport button
  const togglePlay = useCallback(() => {
    if (isMulticam) {
      setPlaying((prev) => {
        if (!prev && playheadRef.current >= takeDuration - 0.05) {
          playheadRef.current = 0;
          setPlayhead(0);
        }
        return !prev;
      });
      return;
    }
    const video = videoRef.current;
    if (!video) return;
    if (video.paused) {
      void video.play()?.catch(() => undefined);
      setPlaying(true);
    } else {
      video.pause();
      setPlaying(false);
    }
  }, [isMulticam, takeDuration, videoRef]);

  const selectSlot = useCallback((slotIndex: number) => {
    const slot = cameraSlots[slotIndex];
    if (!slot) return;
    const resolved = resolveSlotAngleAt(slot, takeStart + playheadRef.current, takeStart);
    onSelectClip(resolved.angle.clip_id);
  }, [cameraSlots, onSelectClip, takeStart]);

  useEffect(() => {
    if (!playbackControlRef) return;
    playbackControlRef.current = { togglePlay, selectSlot };
    return () => { playbackControlRef.current = null; };
  }, [playbackControlRef, selectSlot, togglePlay]);

  // Multicam synchronized playback clock & follower seek/play
  useEffect(() => {
    if (!isMulticam || collapsed || !take) return;

    const syncVideosAt = (head: number, shouldPlay: boolean) => {
      const timelineTime = takeStart + head;
      for (const slot of cameraSlots) {
        const video = videoMapRef.current.get(slot.key);
        if (!video) continue;
        const resolved = resolveSlotAngleAt(slot, timelineTime, takeStart);
        if (resolved.coverage !== "active") {
          if (!video.paused) video.pause();
          if (video.readyState >= 1 && Math.abs(video.currentTime - resolved.wantedSourceTime) > 0.08 && !video.seeking) {
            video.currentTime = resolved.wantedSourceTime;
          }
          continue;
        }
        const tol = shouldPlay ? 0.09 : 0.025;
        if (video.readyState >= 1 && Math.abs(video.currentTime - resolved.wantedSourceTime) > tol && !video.seeking) {
          video.currentTime = resolved.wantedSourceTime;
        }
        if (shouldPlay && video.paused) {
          void video.play()?.catch(() => undefined);
        } else if (!shouldPlay && !video.paused) {
          video.pause();
        }
      }
    };

    if (!playing) {
      syncVideosAt(playheadRef.current, false);
      return;
    }

    syncVideosAt(playheadRef.current, true);
    let rafId = 0;
    let prevNow = performance.now();
    const audioSlot = cameraSlots.find((s) => s.angles.some((a) => a.clip_id === angle?.clip_id)) ?? cameraSlots[0];

    const tick = (now: number) => {
      const dt = Math.min(0.1, Math.max(0, (now - prevNow) / 1000));
      prevNow = now;
      let nextHead = playheadRef.current + dt;

      if (audioSlot) {
        const audioVideo = videoMapRef.current.get(audioSlot.key);
        const resolved = resolveSlotAngleAt(audioSlot, takeStart + playheadRef.current, takeStart);
        if (audioVideo && resolved.coverage === "active" && !audioVideo.paused && !audioVideo.seeking && audioVideo.readyState >= 2) {
          const { tStart, sStart } = angleTimelineBounds(resolved.angle, takeStart);
          const videoHead = (audioVideo.currentTime - sStart) + (tStart - takeStart);
          if (Number.isFinite(videoHead) && videoHead >= 0) {
            nextHead = videoHead;
          }
        }
      }

      if (isSegmentMode && auditionAutoAdvance && listCount > 1 && nextHead >= 3) {
        onAuditionStepNext?.();
        return;
      }

      if (nextHead >= takeDuration) {
        playheadRef.current = takeDuration;
        setPlayhead(takeDuration);
        setPlaying(false);
        syncVideosAt(takeDuration, false);
        return;
      }

      playheadRef.current = nextHead;
      setPlayhead(nextHead);
      syncVideosAt(nextHead, true);
      rafId = globalThis.requestAnimationFrame(tick);
    };

    rafId = globalThis.requestAnimationFrame(tick);
    return () => globalThis.cancelAnimationFrame(rafId);
  }, [
    angle?.clip_id,
    auditionAutoAdvance,
    cameraSlots,
    collapsed,
    isMulticam,
    isSegmentMode,
    listCount,
    onAuditionStepNext,
    playing,
    take,
    takeDuration,
    takeStart,
  ]);

  const handleScrub = (nextHead: number) => {
    const clamped = clamp(nextHead, 0, takeDuration);
    playheadRef.current = clamped;
    setPlayhead(clamped);
    const timelineTime = takeStart + clamped;
    for (const slot of cameraSlots) {
      const video = videoMapRef.current.get(slot.key);
      if (!video || video.readyState < 1) continue;
      const resolved = resolveSlotAngleAt(slot, timelineTime, takeStart);
      if (!video.seeking) video.currentTime = resolved.wantedSourceTime;
    }
  };

  if (!take) {
    return (
      <section className="script-preview-dock is-empty" aria-label="看片预览">
        <div className="script-dock-empty">当前列表没有可预览的 Take。</div>
      </section>
    );
  }

  const canPlaySingle = Boolean(angle && playbackUrl && canPreviewReviewPlayback(angle.playback) && !playbackFailed);

  return (
    <section
      className="script-preview-dock"
      aria-label="看片预览"
      data-orientation={isPortrait ? "portrait" : "landscape"}
    >
      <header className="script-dock-header">
        <div className="script-dock-title">
          <strong title={displayLabel}>{displayLabel}</strong>
          {listIndex >= 0 && listCount > 0 ? (
            <span className="script-dock-counter">{listIndex + 1} / {listCount}</span>
          ) : null}
        </div>
        <div className="script-dock-header-controls">
          <button
            type="button"
            className="secondary script-dock-step"
            disabled={listCount <= 1}
            onClick={onPrev}
            title="上一条 (↑)"
            aria-label="上一条"
          >
            ‹
          </button>
          <button
            type="button"
            className="secondary script-dock-step"
            disabled={listCount <= 1}
            onClick={onNext}
            title="下一条 (↓)"
            aria-label="下一条"
          >
            ›
          </button>
          <button
            type="button"
            className="secondary script-dock-collapse-btn"
            onClick={onToggleCollapsed}
            aria-expanded={!collapsed}
          >
            {collapsed ? "展开看片" : "收起看片"}
          </button>
        </div>
      </header>

      {!collapsed ? (
        <>
          {isMulticam ? (
            <>
              <div
                className={`script-dock-multicam-grid${expandedVideo ? " is-expanded" : ""}`}
                data-orientation={isPortrait ? "portrait" : "landscape"}
                data-cam-count={Math.min(4, cameraSlots.length)}
              >
                {cameraSlots.map((slot, idx) => {
                  const resolved = resolveSlotAngleAt(slot, takeStart + playhead, takeStart);
                  const slotAngle = resolved.angle;
                  const slotUrl = mediaUrlForAngle(slotAngle);
                  const isAudioActive = slot.angles.some((a) => a.clip_id === angle?.clip_id);
                  const slotRatio = aspectByMediaKey.get(mediaAspectKey(slotAngle)) ?? effectiveRatio;
                  const canPreviewSlot = Boolean(slotUrl && canPreviewReviewPlayback(slotAngle.playback));
                  const tileRoles = clipRoles ? clipRoles(slotAngle.clip_id) : [];

                  return (
                    <div
                      key={slot.key}
                      className={`script-dock-tile${isAudioActive ? " is-audio-active" : ""}${resolved.coverage !== "active" ? " is-inactive" : ""}`}
                      style={{ "--tile-ratio": String(slotRatio) } as CSSProperties}
                      data-camera-tone={slot.tone}
                      onClick={() => onSelectClip(slotAngle.clip_id)}
                      onDoubleClick={() => {
                        onSelectClip(slotAngle.clip_id);
                        setMulticamEnabled(false);
                      }}
                      title={`${slot.label} · ${slotAngle.name || ""} (单击切声音 · 双击单机放大)`}
                    >
                      <div className="script-dock-tile-frame">
                        {canPreviewSlot ? (
                          <video
                            ref={(el) => {
                              if (el) videoMapRef.current.set(slot.key, el);
                              else videoMapRef.current.delete(slot.key);
                            }}
                            key={`${take.group_id}-${slot.key}-${slotAngle.clip_id}`}
                            className="script-dock-tile-video"
                            src={slotUrl}
                            muted={!isAudioActive || resolved.coverage !== "active"}
                            playsInline
                            preload="metadata"
                            data-clip-id={slotAngle.clip_id}
                            onLoadedMetadata={(event) => {
                              const v = event.currentTarget;
                              recordVideoAspect(slotAngle, v);
                              if (Math.abs(v.currentTime - resolved.wantedSourceTime) > 0.05) {
                                v.currentTime = resolved.wantedSourceTime;
                              }
                            }}
                            onResize={(event) => recordVideoAspect(slotAngle, event.currentTarget)}
                          />
                        ) : (
                          <div className="script-dock-fallback">不可播</div>
                        )}
                        <span className="script-dock-tile-badge" data-camera-tone={slot.tone}>
                          {idx < 4 ? <kbd>{idx + 1}</kbd> : null}
                          <span>{isPortrait && cameraSlots.length >= 4 ? slot.label.replace(/机$/, "") : slot.label}</span>
                          {slot.angles.length > 1 && !(isPortrait && cameraSlots.length >= 4) ? <small>{slot.angles.length}段</small> : null}
                          {isAudioActive ? <span aria-label="当前声音">🔊</span> : null}
                        </span>
                        {tileRoles.length > 0 ? (
                          <div className="script-dock-tile-roles">
                            {tileRoles.slice(0, 2).map((role) => (
                              <span key={role.key} className="script-dock-tile-role-tag">{role.displayName}</span>
                            ))}
                          </div>
                        ) : null}
                        {resolved.coverage !== "active" ? (
                          <span className="script-dock-tile-status">
                            {resolved.coverage === "before" ? "未开机" : "已停机"}
                          </span>
                        ) : null}
                      </div>
                    </div>
                  );
                })}
              </div>

              <div className="script-dock-transport">
                <button
                  type="button"
                  className="secondary script-dock-play-btn"
                  onClick={togglePlay}
                  aria-label={playing ? "暂停" : "播放"}
                  title="播放 / 暂停 (Space)"
                >
                  {playing ? "❚❚" : "▶"}
                </button>
                <input
                  type="range"
                  className="script-dock-scrubber"
                  aria-label="多机位同步进度"
                  min={0}
                  max={takeDuration}
                  step={0.05}
                  value={Math.min(playhead, takeDuration)}
                  onChange={(event) => handleScrub(Number(event.currentTarget.value))}
                />
                <span className="script-dock-time">
                  {formatSec(playhead)} / {formatSec(takeDuration)}
                </span>
              </div>
            </>
          ) : (
            <div className={`script-dock-single ${isPortrait ? "is-portrait" : "is-landscape"}${expandedVideo ? " is-expanded" : ""}`}>
              <div
                className="script-dock-tile-frame script-dock-single-frame"
                style={{ "--tile-ratio": String(effectiveRatio) } as CSSProperties}
                onDoubleClick={() => {
                  if (cameraSlots.length >= 2) setMulticamEnabled(true);
                }}
                title={cameraSlots.length >= 2 ? "双击切回多机位同播" : undefined}
              >
                {angle?.playback.state === "missing" || angle?.playback.available === false ? (
                  <div className="script-dock-fallback">本机素材未连接</div>
                ) : angle?.playback.state === "unknown" || (!angle?.playback.state && angle?.playback.available === undefined) ? (
                  <div className="script-dock-fallback">本机素材待确认</div>
                ) : canPlaySingle && angle ? (
                  <video
                    ref={videoRef}
                    key={`${take.group_id}-${angle.clip_id}-${playbackRetry}`}
                    className="script-dock-tile-video"
                    src={playbackUrl}
                    controls
                    playsInline
                    preload="metadata"
                    data-clip-id={angle.clip_id}
                    onError={() => {
                      setPlaybackFailed(true);
                      void classifyPlaybackFailure(playbackUrl).then(setFailureDetail);
                    }}
                    onLoadedMetadata={(event) => {
                      const player = event.currentTarget;
                      recordVideoAspect(angle, player);
                      if (start > 0 && start < player.duration) {
                        player.currentTime = start;
                      }
                      if (autoPlayOnStep && autoPlayNonce > 0 && lastAutoPlayedNonceRef.current !== autoPlayNonce) {
                        lastAutoPlayedNonceRef.current = autoPlayNonce;
                        void player.play()?.catch(() => undefined);
                      }
                    }}
                    onResize={(event) => recordVideoAspect(angle, event.currentTarget)}
                    onTimeUpdate={(event) => {
                      const video = event.currentTarget;
                      if (video.currentTime < sourceIn) video.currentTime = sourceIn;
                      if (sourceOut != null && video.currentTime >= sourceOut) {
                        video.pause();
                        return;
                      }
                      if (isSegmentMode && auditionAutoAdvance && listCount > 1 && !video.paused && video.currentTime - start >= 3) {
                        onAuditionStepNext?.();
                      }
                    }}
                  />
                ) : angle && playbackUrl ? (
                  <div className="script-dock-fallback">
                    <span>{failureDetail?.detail ?? "素材无法读取"}</span>
                    <button type="button" className="secondary" onClick={() => setPlaybackRetry((value) => value + 1)}>
                      重试
                    </button>
                  </div>
                ) : (
                  <div className="script-dock-fallback">当前 Take 没有可播放机位。</div>
                )}
              </div>

              {isPortrait ? (
                <div className="script-dock-portrait-side">
                  {angle ? (
                    <div className="script-dock-clip-meta">
                      <span title={angle.name}>{angle.name || "未命名素材"}</span>
                      <span>{(angle.duration ?? take.duration).toFixed(1)}s</span>
                    </div>
                  ) : null}
                  <div className={`script-dock-transcript is-portrait-side${take.transcript.text ? "" : " is-empty"}`}>
                    {take.transcript.text || "无可靠对白"}
                  </div>
                </div>
              ) : null}
            </div>
          )}

          <div className="script-dock-toolbar">
            <div className="script-dock-cameras" role="group" aria-label="机位切换">
              {cameraSlots.map((slot, idx) => {
                const active = slot.angles.some((a) => a.clip_id === angle?.clip_id);
                const resolved = resolveSlotAngleAt(slot, takeStart + playhead, takeStart);
                return (
                  <button
                    key={slot.key}
                    type="button"
                    className={`script-dock-cam-pill${active ? " is-active" : ""}`}
                    data-camera-tone={slot.tone}
                    aria-pressed={active}
                    title={`${resolved.angle.name || slot.label} · ${(resolved.angle.duration ?? take.duration).toFixed(1)}s`}
                    onClick={() => onSelectClip(resolved.angle.clip_id)}
                  >
                    {idx < 4 ? <kbd>{idx + 1}</kbd> : null}
                    <span>{slot.label}</span>
                    {slot.angles.length > 1 ? <small>{slot.angles.length}段</small> : null}
                  </button>
                );
              })}
            </div>
            <div className="script-dock-toggles">
              {cameraSlots.length >= 2 ? (
                <button
                  type="button"
                  className={`script-dock-toggle${multicamEnabled ? " is-active" : ""}`}
                  aria-pressed={multicamEnabled}
                  onClick={() => setMulticamEnabled((v) => !v)}
                  title="切换多机位同播 / 单机放大"
                >
                  {multicamEnabled ? "同播" : "单机"}
                </button>
              ) : null}
              <button
                type="button"
                className={`script-dock-toggle${autoPlayOnStep ? " is-active" : ""}`}
                aria-pressed={autoPlayOnStep}
                onClick={onToggleAutoPlayOnStep}
                title="切条后自动播放"
              >
                自动播
              </button>
              <button
                type="button"
                className={`script-dock-toggle${expandedVideo ? " is-active" : ""}`}
                aria-pressed={expandedVideo}
                onClick={onToggleExpandedVideo}
                title="放大预览"
              >
                放大
              </button>
              {isSegmentMode && onToggleAuditionAutoAdvance ? (
                <button
                  type="button"
                  className={`script-dock-toggle${auditionAutoAdvance ? " is-active" : ""}`}
                  aria-pressed={auditionAutoAdvance}
                  onClick={onToggleAuditionAutoAdvance}
                  title="每条播放 3 秒后自动下一条"
                >
                  3s连播
                </button>
              ) : null}
            </div>
          </div>

          {(!isPortrait || isMulticam) ? (
            <>
              {angle ? (() => {
                const activeSlot = cameraSlots.find((slot) => slot.angles.some((a) => a.clip_id === angle.clip_id));
                const segIdx = activeSlot && activeSlot.angles.length > 1
                  ? activeSlot.angles.findIndex((a) => a.clip_id === angle.clip_id)
                  : -1;
                return (
                  <div className="script-dock-clip-meta">
                    <span title={angle.name}>
                      {angle.name || "未命名素材"}
                      {segIdx >= 0 && activeSlot ? ` (第 ${segIdx + 1}/${activeSlot.angles.length} 段)` : ""}
                    </span>
                    <span>{(angle.duration ?? take.duration).toFixed(1)}s</span>
                  </div>
                );
              })() : null}
              <div className={`script-dock-transcript${take.transcript.text ? "" : " is-empty"}`}>
                {take.transcript.text || "无可靠对白"}
              </div>
            </>
          ) : null}

          <div className="script-dock-roles" aria-label="涉及角色">
            <div className="script-dock-roles-head">
              <span>涉及角色</span>
              {roles.length > 0 ? (
                <div className="script-dock-roles-list">
                  {roles.map((role) => {
                    const isEditing = editingRoleKey === role.key;
                    const kindText = role.kinds.map((k) => (k === "face" ? "脸" : "声")).join("/");
                    const avatarSrc = role.kinds.includes("face") && role.identityId && !failedPortraits[role.identityId]
                      ? identityPortraitSrc(role.identityId)
                      : "";
                    return (
                      <button
                        key={role.key}
                        type="button"
                        className={`script-role-chip${role.confirmed ? " is-confirmed" : " is-candidate"}${role.disposition === "extra" ? " is-extra" : ""}${isEditing ? " is-editing" : ""}`}
                        title={`${role.displayName} (${kindText})${onConfirmIdentity && role.identityId ? " · 点击看脸标记剧本角色" : ""}`}
                        onClick={() => {
                          if (!onConfirmIdentity || !role.identityId) return;
                          if (isEditing) {
                            setEditingRoleKey(null);
                          } else {
                            setEditingRoleKey(role.key);
                            setRoleDraft(role.roleName || "");
                          }
                        }}
                      >
                        {avatarSrc ? (
                          <img
                            className="script-role-avatar"
                            src={avatarSrc}
                            alt=""
                            onError={() => setFailedPortraits((prev) => ({ ...prev, [role.identityId]: true }))}
                          />
                        ) : null}
                        <span>{role.displayName}</span>
                        <small>{kindText}</small>
                      </button>
                    );
                  })}
                </div>
              ) : !hasAnyProjectIdentities && onRunIdentityIndex ? (
                <div className="script-dock-roles-empty">
                  <span>尚未识别镜头角色</span>
                  {identityTaskState === "submitted" && onRefreshIdentities ? (
                    <button type="button" className="secondary" onClick={onRefreshIdentities}>刷新结果</button>
                  ) : (
                    <button
                      type="button"
                      className="secondary"
                      disabled={identityTaskState === "submitting"}
                      onClick={onRunIdentityIndex}
                    >
                      {identityTaskState === "submitting" ? "提交中…" : "识别镜头角色"}
                    </button>
                  )}
                </div>
              ) : (
                <span className="script-dock-roles-none">本条未检出人脸/声纹</span>
              )}
              {onOpenIdentity ? (
                <button type="button" className="secondary script-dock-album-link" onClick={onOpenIdentity}>
                  演员相册 / 整理
                </button>
              ) : null}
            </div>

            {editingRoleKey ? (() => {
              const target = roles.find((r) => r.key === editingRoleKey);
              if (!target || !onConfirmIdentity || !target.identityId) return null;
              const previewSrc = target.kinds.includes("face") && !failedPortraits[target.identityId]
                ? identityPortraitSrc(target.identityId)
                : "";
              const saveRole = async (nextRole: string) => {
                const clean = nextRole.trim();
                if (!clean || roleSaving) return;
                setRoleSaving(true);
                try {
                  await onConfirmIdentity(target.identityId, target.label || clean, clean);
                  if (alsoAddToAlbum && target.kinds.includes("face") && onAddToCastAlbum) {
                    await onAddToCastAlbum(clean, target.identityId, target.label || "");
                  }
                  setEditingRoleKey(null);
                } finally {
                  setRoleSaving(false);
                }
              };
              const albumRoleNames = new Set(castAlbumRoles.map((r) => r.role_name));
              const extraScriptChars = scriptCharacters.filter((c) => !albumRoleNames.has(c));
              return (
                <div className="script-dock-role-editor">
                  <div className="script-role-editor-preview">
                    {previewSrc ? (
                      <img
                        className="script-role-editor-face"
                        src={previewSrc}
                        alt={`${target.displayName} 人脸`}
                        onError={() => setFailedPortraits((prev) => ({ ...prev, [target.identityId]: true }))}
                      />
                    ) : (
                      <div className="script-role-editor-face is-placeholder">
                        {target.kinds.includes("face") ? "无裁切" : "声纹"}
                      </div>
                    )}
                    <div className="script-role-editor-info">
                      <strong>{target.displayName}</strong>
                      <small>{target.kinds.map((k) => (k === "face" ? "人脸" : "声纹")).join(" / ")}</small>
                      <div className="script-role-editor-info-actions">
                        <button
                          type="button"
                          className="secondary"
                          onClick={() => {
                            if (target.clipIds[0]) onSelectClip(target.clipIds[0]);
                            const targetSec = clamp(target.firstAppearanceSec, 0, takeDuration);
                            if (isMulticam) {
                              handleScrub(targetSec);
                            } else if (videoRef.current) {
                              videoRef.current.currentTime = targetSec;
                            }
                          }}
                        >
                          定位到画面
                        </button>
                        <button
                          type="button"
                          className="secondary"
                          disabled={roleSaving}
                          onClick={() => {
                            setRoleSaving(true);
                            void onConfirmIdentity(target.identityId, target.label || "群演", "群演", "extra")
                              .then(() => setEditingRoleKey(null))
                              .finally(() => setRoleSaving(false));
                          }}
                        >
                          标为群演
                        </button>
                        <button
                          type="button"
                          className="secondary is-danger-subtle"
                          disabled={roleSaving}
                          onClick={() => {
                            setRoleSaving(true);
                            void onConfirmIdentity(target.identityId, target.label || "", target.roleName || "", "ignored")
                              .then(() => setEditingRoleKey(null))
                              .finally(() => setRoleSaving(false));
                          }}
                        >
                          忽略废人脸
                        </button>
                      </div>
                    </div>
                  </div>
                  {target.kinds.includes("face") && onAddToCastAlbum ? (
                    <label className="script-dock-album-optin">
                      <input
                        type="checkbox"
                        checked={alsoAddToAlbum}
                        onChange={(event) => setAlsoAddToAlbum(event.target.checked)}
                      />
                      <span>同时将此脸收入该角色相册</span>
                    </label>
                  ) : null}
                  {castAlbumRoles.length > 0 ? (
                    <div className="script-dock-album-picks" aria-label="演员相册快速选择">
                      {castAlbumRoles.map((albumRole) => {
                        const refPhoto = albumRole.photos[0];
                        return (
                          <button
                            key={albumRole.role_id}
                            type="button"
                            className="secondary script-dock-album-card"
                            disabled={roleSaving}
                            onClick={() => void saveRole(albumRole.role_name)}
                          >
                            {refPhoto ? (
                              <img src={albumPhotoSrc(refPhoto.photo_id)} alt={albumRole.role_name} />
                            ) : (
                              <span className="script-dock-album-initial">{albumRole.role_name.slice(0, 1)}</span>
                            )}
                            <span>{albumRole.role_name}</span>
                          </button>
                        );
                      })}
                    </div>
                  ) : null}
                  {extraScriptChars.length > 0 ? (
                    <div className="script-dock-role-picks">
                      {extraScriptChars.slice(0, 8).map((charName) => (
                        <button
                          key={charName}
                          type="button"
                          className="secondary"
                          disabled={roleSaving}
                          onClick={() => void saveRole(charName)}
                        >
                          {charName}
                        </button>
                      ))}
                    </div>
                  ) : null}
                  <form
                    className="script-dock-role-form"
                    onSubmit={(event) => {
                      event.preventDefault();
                      void saveRole(roleDraft);
                    }}
                  >
                    <input
                      type="text"
                      value={roleDraft}
                      onChange={(event) => setRoleDraft(event.target.value)}
                      placeholder="输入剧本角色名"
                      aria-label="输入剧本角色名"
                      disabled={roleSaving}
                    />
                    <button type="submit" disabled={roleSaving || !roleDraft.trim()}>标记角色</button>
                    <button type="button" className="secondary" onClick={() => setEditingRoleKey(null)}>取消</button>
                  </form>
                </div>
              );
            })() : null}
          </div>

          {slateLinkage}
          {actionDialogue}
          {assignmentDecision}
        </>
      ) : null}

      <div className="script-dock-actions">
        {isExcluded ? (
          <button type="button" disabled={saving} onClick={onRestore}>
            恢复到待归集
          </button>
        ) : (
          <>
            {isMappedToSelectedBlock ? (
              <span className="script-dock-mapped-badge">已挂到此段</span>
            ) : (
              <button
                type="button"
                disabled={!canPlaceOnSelectedBlock || saving}
                onClick={onPlace}
                title="挂到当前段 (Enter)"
              >
                {placeLabel}
              </button>
            )}
            <button
              type="button"
              className="secondary is-danger-subtle"
              disabled={saving}
              onClick={onExclude}
              title="排除并看下一条 (X)"
            >
              排除
            </button>
          </>
        )}

        <details className="script-dock-more">
          <summary>更多</summary>
          <div className="script-dock-more-menu">
            <div className="script-dock-more-links">
              {onOpenReview ? (
                <button type="button" className="secondary" onClick={onOpenReview}>
                  去审阅看片
                </button>
              ) : null}
              {onOpenSlate ? (
                <button type="button" className="secondary" onClick={onOpenSlate}>
                  在场记中打开
                </button>
              ) : null}
              {canClearPlacement ? (
                <button type="button" className="secondary is-danger-subtle" disabled={saving} onClick={onClearPlacement}>
                  清除人工归集
                </button>
              ) : null}
            </div>
            <AuditEvidencePanel take={take} selectedAngle={angle} />
            {take.candidates.length > 0 ? (
              <div className="script-dock-candidates">
                <p className="eyebrow">候选关系</p>
                {take.candidates.slice(0, 3).map((candidate) => (
                  <CandidateEvidence candidate={candidate} key={candidate.candidate_id} />
                ))}
              </div>
            ) : null}
          </div>
        </details>
      </div>

      {!collapsed ? (
        <div className="script-dock-shortcuts" aria-hidden="true">
          ↑↓ 切条 · Space 播停 · 1-4 机位 · {isExcluded ? "R 恢复" : "X 排除 · Enter 挂段"}
        </div>
      ) : null}
    </section>
  );
}
