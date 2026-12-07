import { http } from '@kit.NetworkKit';
import { asset } from '@kit.AssetStoreKit';
import { util } from '@kit.ArkTS';
import { BusinessError } from '@kit.BasicServicesKit';

export type Channel = 'dots' | 'codex';

export interface Host {
  origin: string;
  token: string;
}

export interface Status {
  project: string;
  dots: boolean;
  codex: boolean;
  stream?: boolean;
  dotsConfigured?: boolean;
}

export interface Thread {
  id: string;
  title: string;
  created: number;
}

export interface Turn {
  id: string;
  prompt: string;
  created: number;
  state: string;
  reply: string;
  started?: number;
  finished?: number;
  error?: string;
  project?: string;
  attachmentName?: string;
}

export interface Attachment { name: string; mime: string; data: string; }
export interface Project { id: string; name: string; write: boolean; }
export interface Activity { id: string; state: string; finished?: number; }
export interface Submission {
  id: string;
  thread: string;
  prompt: string;
  attachment?: Attachment;
  project?: string;
  write?: boolean;
}

interface TurnList { items: Turn[]; }
interface ThreadList { items: Thread[]; }
interface ProjectList { items: Project[]; }
interface ErrorPayload { error: string; }

export class GatewayFailure extends Error {
  readonly status: number;
  readonly confirmed: boolean;

  constructor(message: string, status: number, confirmed: boolean = false) {
    super(message);
    this.status = status;
    this.confirmed = confirmed;
  }
}
function credentialAlias(): asset.AssetMap {
  const query: asset.AssetMap = new Map();
  query.set(asset.Tag.ALIAS, new util.TextEncoder().encodeInto('dotscodex.mobile.host'));
  return query;
}

export async function loadHost(): Promise<Host | undefined> {
  const query = credentialAlias();
  query.set(asset.Tag.RETURN_TYPE, asset.ReturnType.ALL);
  try {
    const matches = await asset.query(query);
    const secret = matches[0]?.get(asset.Tag.SECRET) as Uint8Array | undefined;
    if (secret) {
      const decoder = util.TextDecoder.create('utf-8');
      return JSON.parse(decoder.decodeToString(secret)) as Host;
    }
  } catch (cause) {
    if ((cause as BusinessError).code !== 24000002) {
      throw new Error('无法读取已保存的主机连接');
    }
  }
  return undefined;
}

export async function saveHost(host: Host): Promise<void> {
  const values: asset.AssetMap = new Map();
  values.set(asset.Tag.SECRET, new util.TextEncoder().encodeInto(JSON.stringify(host)));
  const attributes = credentialAlias();
  attributes.set(asset.Tag.SECRET, values.get(asset.Tag.SECRET) as Uint8Array);
  try {
    await asset.add(attributes);
  } catch (cause) {
    if ((cause as BusinessError).code !== 24000003) {
      throw new Error('无法保存主机连接');
    }
    await asset.update(credentialAlias(), values);
  }
}

export function validateHost(origin: string, token: string): Host {
  const normalized = origin.trim().replace(/\/+$/, '');
  if (normalized.length > 250 || !/^https:\/\/[a-z0-9.-]+(?::[0-9]{1,5})?$/i.test(normalized)) {
    throw new Error('请输入 HTTPS 主机地址，例如 https://chat.example.com');
  }
  const key = token.trim();
  if (!/^[A-Za-z0-9_-]{24,128}$/.test(key)) {
    throw new Error('请输入主机口令');
  }
  return { origin: normalized, token: key };
}

export class Gateway {
  private host: Host;

  constructor(host: Host) {
    this.host = host;
  }

  private async call(path: string, data?: string): Promise<string> {
    const request = http.createHttp();
    try {
      const response = await request.request(this.host.origin + path, {
        method: data ? http.RequestMethod.POST : http.RequestMethod.GET,
        header: { Authorization: 'Bearer ' + this.host.token, 'Content-Type': 'application/json' },
        extraData: data,
        connectTimeout: 8000,
        readTimeout: 12000,
        expectDataType: http.HttpDataType.STRING
      }).catch((cause: BusinessError): http.HttpResponse => {
        if (cause.code === 2300028 || (cause.message ?? '').toLowerCase().includes('timeout')) {
          throw new Error('连接主机超时，请核对主机地址和当前网络后重试。');
        }
        throw new Error('无法连接主机，请检查主机地址和 HTTPS 连接。');
      });
      if (response.responseCode >= 200 && response.responseCode < 300 && typeof response.result === 'string') {
        return response.result;
      }
      if (response.responseCode === 401) {
        throw new GatewayFailure('主机口令不正确', 401);
      }
      let message = '主机返回错误（' + response.responseCode + '）';
      let confirmed = false;
      try {
        const payload = JSON.parse(response.result as string) as ErrorPayload;
        message = payload.error || message;
        confirmed = !!payload.error;
      } catch (_) {}
      throw new GatewayFailure(message, response.responseCode, confirmed);
    } finally {
      request.destroy();
    }
  }

  async status(): Promise<Status> {
    return JSON.parse(await this.call('/v1/status')) as Status;
  }

  async threads(channel: Channel): Promise<Thread[]> {
    return (JSON.parse(await this.call('/v1/' + channel + '/threads')) as ThreadList).items;
  }

  async turns(channel: Channel, thread: string): Promise<Turn[]> {
    return (JSON.parse(await this.call('/v1/' + channel + '/threads/' + thread)) as TurnList).items;
  }

  async submit(channel: Channel, body: Submission): Promise<void> {
    await this.call('/v1/' + channel + '/turns', JSON.stringify(body));
  }

  async cancel(channel: Channel, id: string): Promise<void> {
    await this.call('/v1/' + channel + '/turns/' + id + '/cancel', '{}');
  }

  async activity(channel: Channel, id: string): Promise<Activity> {
    return JSON.parse(await this.call('/v1/' + channel + '/turns/' + id)) as Activity;
  }

  async projects(): Promise<Project[]> {
    return (JSON.parse(await this.call('/v1/projects')) as ProjectList).items;
  }
}
