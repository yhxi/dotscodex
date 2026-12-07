import { fileIo as fs, fileUri, picker } from '@kit.CoreFileKit';
import { common } from '@kit.AbilityKit';
import { util } from '@kit.ArkTS';
import { notificationManager } from '@kit.NotificationKit';
import { Attachment, Channel, Submission } from './Gateway';

export interface Pending { channel: Channel; body: Submission; }
export interface Watched { channel: Channel; id: string; thread: string; }
export interface Journal {
  origin: string;
  channel: Channel;
  dots: string;
  codex: string;
  pending?: Pending;
  watched: Watched[];
  notify: boolean;
}

export class TaskJournal {
  private path: string;
  private writes: Promise<void> = Promise.resolve();

  constructor(context: common.UIAbilityContext) {
    this.path = context.filesDir + '/task-journal.json';
  }

  async load(origin: string): Promise<Journal | undefined> {
    try {
      const data = JSON.parse(await fs.readText(this.path)) as Journal;
      return data.origin === origin ? data : undefined;
    } catch (_) {
      return undefined;
    }
  }

  save(data: Journal): Promise<void> {
    const content = JSON.stringify(data);
    const path = this.path;
    const job = this.writes.then(async (): Promise<void> => {
      const next = path + '.part';
      const output = await fs.open(next, fs.OpenMode.CREATE | fs.OpenMode.WRITE_ONLY | fs.OpenMode.TRUNC);
      try {
        await fs.write(output.fd, content);
      } finally {
        await fs.close(output);
      }
      await fs.rename(next, path);
    });
    this.writes = job.catch((): void => {});
    return job;
  }
}

export async function pickAttachment(context: common.UIAbilityContext): Promise<Attachment | undefined> {
  const options = new picker.DocumentSelectOptions();
  options.maxSelectNumber = 1;
  const files = await new picker.DocumentViewPicker(context).select(options);
  if (!files.length) {
    return undefined;
  }
  const name = new fileUri.FileUri(files[0]).name;
  const lower = name.toLowerCase();
  const mime = lower.endsWith('.png') ? 'image/png' : /\.jpe?g$/.test(lower) ? 'image/jpeg' :
    /\.(txt|md|csv|log|json)$/.test(lower) ? 'text/plain' : '';
  if (!mime) {
    throw new Error('请选择 JPEG、PNG 或纯文本文档。');
  }
  const input = await fs.open(files[0], fs.OpenMode.READ_ONLY);
  try {
    const size = (await fs.stat(input.fd)).size;
    const limit = mime === 'text/plain' ? 65536 : 524288;
    if (!size || size > limit) {
      throw new Error('图片限 512 KB，文本限 64 KB。');
    }
    const buffer = new ArrayBuffer(size);
    const read = await fs.read(input.fd, buffer);
    if (read !== size) {
      throw new Error('无法完整读取附件，请重试。');
    }
    return { name: name.slice(0, 120), mime: mime, data: new util.Base64Helper().encodeToStringSync(new Uint8Array(buffer)) };
  } finally {
    await fs.close(input);
  }
}

export async function enableCompletionNotices(context: common.UIAbilityContext): Promise<boolean> {
  if (!(await notificationManager.isNotificationEnabled())) {
    await notificationManager.requestEnableNotification(context);
  }
  return await notificationManager.isNotificationEnabled();
}

export async function publishCompletion(id: string, label: string): Promise<void> {
  const number = parseInt(id.replace(/-/g, '').slice(0, 7), 16);
  await notificationManager.publish({ id: number, content: {
    notificationContentType: notificationManager.ContentType.NOTIFICATION_CONTENT_BASIC_TEXT,
    normal: { title: 'DotsCodex', text: label }
  } });
}
