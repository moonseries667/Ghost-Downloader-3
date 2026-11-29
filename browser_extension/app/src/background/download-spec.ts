import type {Resource} from "../shared/types";
import {isCatCatchM3u8, isCatCatchMpd} from "../shared/cat-catch";
import {fileExtension, filenameFromUrl} from "../shared/utils";

// The extension names a browser-sourced task because only the browser has the page context;
// size is just an initial value the desktop corrects, since the browser may report the gzip length.

export interface ResourceTaskOptions {
  url: string;
  headers: Record<string, string>;
  filename: string;
  size: number;
  supportsRange: boolean;
}

// Minimal shape resourceNameFromCapture reads; CapturePayload (cat-catch addMedia path)
// structurally satisfies it.
export interface ResourceNameInput {
  url: string;
  filename?: string;
  mime?: string;
  ext?: string;
}

const MIME_EXTENSIONS: Record<string, string> = {
  "application/dash+xml": "mpd",
  "application/mpegurl": "m3u8",
  "application/vnd.apple.mpegurl": "m3u8",
  "application/x-mpegurl": "m3u8",
  "audio/aac": "aac",
  "audio/flac": "flac",
  "audio/mp4": "m4a",
  "audio/mpeg": "mp3",
  "audio/ogg": "ogg",
  "audio/wav": "wav",
  "audio/webm": "webm",
  "video/mp2t": "ts",
  "video/mp4": "mp4",
  "video/quicktime": "mov",
  "video/webm": "webm",
  "video/x-flv": "flv",
  "video/x-m4v": "m4v",
  "video/x-ms-wmv": "wmv",
};

function cleanFilename(value?: string): string {
  return (value ?? "")
    .trim()
    .replace(/[<>:"/\\|?*\x00-\x1f]+/g, " ")
    .replace(/\s+/g, " ")
    .replace(/[. ]+$/g, "")
    .trim()
    .slice(0, 160);
}

function extensionFromMime(mime?: string): string {
  const type = mime?.split(";")[0]?.trim().toLowerCase() ?? "";
  return MIME_EXTENSIONS[type] ?? "";
}

function filenameWithExtension(baseName: string, extension: string): string {
  const trimmedBaseName = cleanFilename(baseName) || "resource";
  const normalizedExt = extension.trim().replace(/^\./, "").toLowerCase();
  if (!normalizedExt) {
    return trimmedBaseName;
  }
  if (fileExtension(trimmedBaseName) === normalizedExt) {
    return trimmedBaseName;
  }
  return `${trimmedBaseName}.${normalizedExt}`;
}

// Capture-time name for a resource discovered via cat-catch's addMedia path.
export function resourceNameFromCapture(payload: ResourceNameInput): string {
  const ext = payload.ext?.trim() || extensionFromMime(payload.mime);
  const explicit = cleanFilename(payload.filename);
  if (explicit) {
    return ext && !fileExtension(explicit) ? filenameWithExtension(explicit, ext) : explicit;
  }

  const fromUrl = cleanFilename(filenameFromUrl(payload.url));
  if (fromUrl) {
    return ext ? filenameWithExtension(fromUrl, ext) : fromUrl;
  }

  return ext ? filenameWithExtension("resource", ext) : "resource";
}

const GENERIC_X_NAV_LABELS = new Set([
  "主页",
  "home",
  "探索",
  "explore",
  "书签",
  "bookmarks",
  "通知",
  "notifications",
  "消息",
  "messages",
  "搜索",
  "search",
  "for you",
  "following",
]);

function stripExtension(name: string): string {
  const dotIndex = name.lastIndexOf(".");
  return dotIndex > 0 ? name.slice(0, dotIndex) : name;
}

export function isGenericXTitle(title: string): boolean {
  const normalized = title
    .trim()
    .replace(/^\(\d+\+?\)\s*/, "")
    .replace(/[<>:"/\\|?*\x00-\x1f]+/g, " ")
    .replace(/\s+/g, " ")
    .trim()
    .toLowerCase();
  if (!normalized) {
    return false;
  }
  if (normalized === "x" || normalized === "twitter") {
    return true;
  }
  for (const suffix of [" x", " twitter"]) {
    if (normalized.endsWith(suffix)) {
      const label = normalized.slice(0, -suffix.length).trim();
      if (GENERIC_X_NAV_LABELS.has(label)) {
        return true;
      }
    }
  }
  return false;
}

export function xMediaFallbackBaseName(url: string): string {
  let parsed: URL;
  try {
    parsed = new URL(url);
  } catch {
    return "";
  }
  if (!/(^|\.)twimg\.com$/i.test(parsed.hostname)) {
    return "";
  }

  const videoMatch = /\/(?:amplify_video|ext_tw_video)\/([^/?#]+)/i.exec(parsed.pathname);
  if (videoMatch?.[1]) {
    const id = cleanFilename(stripExtension(videoMatch[1]));
    if (id) {
      return `X_video_${id}`;
    }
  }

  const gifMatch = /\/tweet_video\/([^/?#]+)/i.exec(parsed.pathname);
  if (gifMatch?.[1]) {
    const id = cleanFilename(stripExtension(gifMatch[1]));
    if (id) {
      return `X_gif_${id}`;
    }
  }

  const urlStem = cleanFilename(stripExtension(filenameFromUrl(url)));
  return urlStem ? `X_media_${urlStem}` : "X_media";
}

function resourceNameParts(resource: Resource): {
  baseName: string;
  extension: string;
  isManifest: boolean;
} {
  const urlFilename = filenameFromUrl(resource.url);
  const current = cleanFilename(resource.filename || urlFilename);
  const urlExtension = fileExtension(urlFilename);
  const manifestExtension = isCatCatchM3u8(urlExtension, resource.mime) ? "m3u8"
    : isCatCatchMpd(urlExtension, resource.mime) ? "mpd"
      : "";
  const extension = manifestExtension
    || fileExtension(current)
    || urlExtension
    || extensionFromMime(resource.mime);
  const title = cleanFilename(resource.pageTitle);
  const xFallback = isGenericXTitle(resource.pageTitle) ? xMediaFallbackBaseName(resource.url) : "";
  const baseName = xFallback || title || current || "resource";
  const isManifest = Boolean(manifestExtension) || extension === "m3u8" || extension === "m3u" || extension === "mpd";
  return { baseName, extension, isManifest };
}

// Task name derived from a captured resource; prefers the page title.
export function taskNameForResource(resource: Resource): string {
  const { baseName, extension } = resourceNameParts(resource);
  return filenameWithExtension(baseName, extension);
}

// Manifest downloads (m3u8/mpd) omit the manifest suffix so desktop remuxing won't append .mp4 onto .m3u8.
export function taskTitleForResource(resource: Resource): string {
  const { baseName, extension, isManifest } = resourceNameParts(resource);
  if (!isManifest) {
    return filenameWithExtension(baseName, extension);
  }
  const stripped = cleanFilename(baseName.replace(/\.(?:m3u8|m3u|mpd)$/i, ""));
  return stripped || cleanFilename(baseName) || "resource";
}

// 资源 → ResourceTaskOptions.
export function toResourceTaskOptions(resource: Resource): ResourceTaskOptions {
  return {
    url: resource.url,
    headers: resource.requestHeaders,
    filename: taskNameForResource(resource),
    size: resource.size,
    supportsRange: resource.supportsRange,
  };
}
