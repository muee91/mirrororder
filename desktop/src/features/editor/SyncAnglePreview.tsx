import { useCallback, useEffect, useRef, useState, type RefObject, type VideoHTMLAttributes } from "react";

const PLAYBACK_DRIFT_SECONDS = 0.06;
const SEEK_TOLERANCE_SECONDS = 0.000001;

export interface SyncPreviewClock extends Pick<VideoHTMLAttributes<HTMLVideoElement>,
  "onLoadedMetadata" | "onSeeked" | "onPlay" | "onPause" | "onTimeUpdate" | "onEnded" | "onError"> {
  video: RefObject<HTMLVideoElement | null>;
}

interface Props {
  src: string;
  sourceTime: number;
  playing: boolean;
  muteListening?: boolean;
  fallbackAudio?: boolean;
  panLeft?: boolean;
  clock?: SyncPreviewClock;
  onVideoAspect?: (ratio: number) => void;
}

export function SyncAnglePreview({ src, sourceTime, playing, muteListening = false, fallbackAudio = false, panLeft = false, clock, onVideoAspect }: Props) {
  const videoRef = useRef<HTMLVideoElement | null>(null);
  const pannerRef = useRef<{ ctx: AudioContext; panner: StereoPannerNode; el: HTMLVideoElement } | null>(null);
  const [hasMetadata, setHasMetadata] = useState(false);
  const [failed, setFailed] = useState(false);
  const clockRef = clock?.video;
  const attach = useCallback((video: HTMLVideoElement | null) => {
    if (clockRef && (video || clockRef.current === videoRef.current)) clockRef.current = video;
    videoRef.current = video;
  }, [clockRef]);

  useEffect(() => {
    const video = videoRef.current;
    if (!video || !clock) return;
    if (!panLeft) {
      if (pannerRef.current && pannerRef.current.el === video) pannerRef.current.panner.pan.value = 0;
      return;
    }
    try {
      const AudioCtx = globalThis.AudioContext || (globalThis as unknown as { webkitAudioContext?: typeof AudioContext }).webkitAudioContext;
      if (!AudioCtx) return;
      if (!pannerRef.current || pannerRef.current.el !== video) {
        const ctx = new AudioCtx();
        const source = ctx.createMediaElementSource(video);
        const panner = ctx.createStereoPanner();
        source.connect(panner).connect(ctx.destination);
        pannerRef.current = { ctx, panner, el: video };
      }
      if (pannerRef.current.ctx.state === "suspended") void pannerRef.current.ctx.resume().catch(() => undefined);
      pannerRef.current.panner.pan.value = -1;
    } catch {
      // Safe fallback when Web Audio is unavailable.
    }
  }, [panLeft, clock, src]);

  useEffect(() => () => {
    if (pannerRef.current) {
      void pannerRef.current.ctx.close().catch(() => undefined);
      pannerRef.current = null;
    }
  }, []);

  useEffect(() => {
    const video = videoRef.current;
    if (!video || !hasMetadata || failed || clockRef) return;
    if (!playing && !video.paused) video.pause();

    const lastTime = Number.isFinite(video.duration) ? Math.max(0, video.duration - SEEK_TOLERANCE_SECONDS) : sourceTime;
    const wanted = Math.min(sourceTime, lastTime);
    const tolerance = playing && !video.paused ? PLAYBACK_DRIFT_SECONDS : SEEK_TOLERANCE_SECONDS;
    if ((!playing || !video.seeking) && Math.abs(video.currentTime - wanted) > tolerance) {
      video.currentTime = wanted;
    }
    if (playing && video.paused) {
      void video.play().catch((error: unknown) => {
        if (video !== videoRef.current || (error instanceof DOMException && error.name === "AbortError")) return;
        if (video.error) setFailed(true);
      });
    }
  }, [clockRef, failed, hasMetadata, playing, sourceTime]);

  return <>
    <video className="multicam-sync-video" ref={attach} src={src} aria-hidden="true"
      data-listening={clock ? "" : undefined} muted={(!clock && !fallbackAudio) || muteListening} hidden={failed} playsInline preload="auto"
      onLoadedMetadata={event => {
        setHasMetadata(true);
        const target = event.currentTarget;
        if (target.videoWidth > 0 && target.videoHeight > 0) {
          onVideoAspect?.(target.videoWidth / target.videoHeight);
        }
        clock?.onLoadedMetadata?.(event);
      }}
      onError={event => { setFailed(true); clock?.onError?.(event); }}
      onSeeked={clock?.onSeeked} onPlay={clock?.onPlay} onPause={clock?.onPause}
      onTimeUpdate={clock?.onTimeUpdate} onEnded={clock?.onEnded} />
    {failed && <span className="multicam-sync-angle-placeholder">无法预览</span>}
  </>;
}
