import { common } from '@kit.AbilityKit';
import { request } from '@kit.BasicServicesKit';
import { fileIo as fs } from '@kit.CoreFileKit';
import { cryptoFramework } from '@kit.CryptoArchitectureKit';
import { http } from '@kit.NetworkKit';

const REPO = 'yhxi/dotscodex';
export const RELEASES_PAGE = 'https://github.com/' + REPO + '/releases';
const API_URL = 'https://api.github.com/repos/' + REPO + '/releases?per_page=30';
const HAP_NAME = /^DotsCodex-v(\d+\.\d+\.\d+)-unsigned\.hap$/;
const APP_TAG = /^app-v(\d+\.\d+\.\d+)$/;

interface GitHubAsset {
  name: string;
  browser_download_url: string;
  size: number;
  digest?: string;
}

interface GitHubRelease {
  tag_name: string;
  body?: string;
  draft: boolean;
  prerelease: boolean;
  assets: GitHubAsset[];
}

export interface AppRelease {
  version: string;
  name: string;
  url: string;
  notes: string;
  size: number;
  digest: string;
}

export function compareVersions(first: string, second: string): number {
  const a = first.split('.');
  const b = second.split('.');
  for (let i = 0; i < 3; i++) {
    const difference = Number(a[i]) - Number(b[i]);
    if (difference !== 0) {
      return difference;
    }
  }
  return 0;
}

export function selectAppRelease(releases: GitHubRelease[]): AppRelease | undefined {
  let latest: AppRelease | undefined;
  for (const release of releases) {
    const tag = APP_TAG.exec(release.tag_name);
    if (release.draft || release.prerelease || !tag || !Array.isArray(release.assets)) {
      continue;
    }
    const version = tag[1];
    const name = 'DotsCodex-v' + version + '-unsigned.hap';
    const url = RELEASES_PAGE + '/download/' + release.tag_name + '/' + name;
    const asset = release.assets.find((item: GitHubAsset): boolean =>
      item.name === name && item.browser_download_url === url && Number.isSafeInteger(item.size) && item.size >= 22);
    if (asset && (!latest || compareVersions(version, latest.version) > 0)) {
      latest = { version: version, name: name, url: url, size: asset.size, digest: asset.digest ?? '',
        notes: typeof release.body === 'string' ? release.body.trim().slice(0, 4000) : '' };
    }
  }
  return latest;
}

export async function checkAppUpdate(): Promise<AppRelease | undefined> {
  const client = http.createHttp();
  try {
    let response: http.HttpResponse;
    try {
      response = await client.request(API_URL, {
        method: http.RequestMethod.GET,
        header: { 'User-Agent': 'DotsCodex-HarmonyOS', 'Accept': 'application/vnd.github+json' },
        connectTimeout: 8000,
        readTimeout: 10000,
        usingCache: false,
        expectDataType: http.HttpDataType.STRING
      });
    } catch (_) {
      throw new Error('暂时无法访问 GitHub，请稍后重试。');
    }
    if (response.responseCode === 403 || response.responseCode === 429) {
      throw new Error('GitHub 暂时限制了请求，请稍后重试。');
    }
    if (response.responseCode !== 200) {
      throw new Error('GitHub 返回 HTTP ' + response.responseCode + '。');
    }
    if (typeof response.result !== 'string') {
      throw new Error('GitHub 返回的版本信息无法读取。');
    }
    const releases = JSON.parse(response.result) as GitHubRelease[];
    if (!Array.isArray(releases)) {
      throw new Error('GitHub 返回的版本信息无法读取。');
    }
    return selectAppRelease(releases);
  } finally {
    client.destroy();
  }
}

function pathFor(context: common.UIAbilityContext, release: AppRelease): string {
  if (!HAP_NAME.test(release.name)) {
    throw new Error('更新包文件名无效。');
  }
  return context.cacheDir + '/updates/' + release.name;
}

async function validHap(path: string, release: AppRelease): Promise<boolean> {
  try {
    const info = await fs.stat(path);
    if (!info.isFile() || info.size !== release.size) {
      return false;
    }
    const file = await fs.open(path, fs.OpenMode.READ_ONLY);
    try {
      const buffer = new ArrayBuffer(65536);
      let count = await fs.read(file.fd, buffer);
      const bytes = new Uint8Array(buffer);
      if (count < 4 || bytes[0] !== 80 || bytes[1] !== 75 || bytes[2] !== 3 || bytes[3] !== 4) {
        return false;
      }
      if (!release.digest) {
        const tail = new ArrayBuffer(Math.min(info.size, 65557));
        fs.lseek(file.fd, info.size - tail.byteLength, fs.WhenceType.SEEK_SET);
        const length = await fs.read(file.fd, tail);
        const end = new Uint8Array(tail);
        for (let i = length - 22; i >= 0; i--) {
          if (end[i] === 80 && end[i + 1] === 75 && end[i + 2] === 5 && end[i + 3] === 6 &&
            i + 22 + end[i + 20] + 256 * end[i + 21] === length) {
            return true;
          }
        }
        return false;
      }
      if (!/^sha256:[a-f0-9]{64}$/i.test(release.digest)) {
        return false;
      }
      const hash = cryptoFramework.createMd('SHA256');
      let read = 0;
      while (count > 0) {
        await hash.update({ data: new Uint8Array(buffer, 0, count) });
        read += count;
        if (read >= info.size) {
          break;
        }
        count = await fs.read(file.fd, buffer);
      }
      let actual = '';
      const digest = await hash.digest();
      for (const byte of digest.data) {
        actual += byte.toString(16).padStart(2, '0');
      }
      return read === info.size && 'sha256:' + actual === release.digest.toLowerCase();
    } finally {
      await fs.close(file);
    }
  } catch (_) {
    return false;
  }
}

export async function downloadedHap(context: common.UIAbilityContext, release: AppRelease): Promise<string> {
  const path = pathFor(context, release);
  return await validHap(path, release) ? path : '';
}

let activeDownload: Promise<string> | undefined;

export async function downloadHap(context: common.UIAbilityContext, release: AppRelease,
  progress: (percent: number) => void): Promise<string> {
  if (activeDownload) {
    throw new Error('已有安装包在下载，请稍后再试。');
  }
  activeDownload = savePackage(context, release, progress);
  try {
    return await activeDownload;
  } finally {
    activeDownload = undefined;
  }
}

async function savePackage(context: common.UIAbilityContext, release: AppRelease,
  progress: (percent: number) => void): Promise<string> {
  const path = pathFor(context, release);
  if (await validHap(path, release)) {
    return path;
  }
  const dir = context.cacheDir + '/updates';
  const part = path + '.part';
  try {
    if (!(await fs.access(dir).catch((): boolean => false))) {
      await fs.mkdir(dir, true);
    }
    await fs.unlink(part).catch((): void => {});
    const task = await request.downloadFile(context, {
      url: release.url, filePath: part, enableMetered: true, background: false
    });
    await new Promise<void>((resolve, reject) => {
      task.on('progress', (received: number, total: number): void => {
        const size = total > 0 ? total : release.size;
        progress(Math.min(99, Math.round(received * 100 / size)));
      });
      task.on('fail', (code: number): void => { reject(new Error('下载失败（' + code + '）。')); });
      task.on('complete', (): void => { resolve(); });
    });
    if (!(await validHap(part, release))) {
      throw new Error('安装包校验失败，请重新下载。');
    }
    await fs.unlink(path).catch((): void => {});
    await fs.rename(part, path);
    const names = await fs.listFile(dir).catch((): string[] => []);
    for (const name of names) {
      if (name !== release.name && (HAP_NAME.test(name) || HAP_NAME.test(name.replace(/\.part$/, '')))) {
        await fs.unlink(dir + '/' + name).catch((): void => {});
      }
    }
    return path;
  } catch (error) {
    await fs.unlink(part).catch((): void => {});
    throw new Error((error as Error).message || '下载失败，请稍后重试。');
  }
}
