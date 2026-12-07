import { util } from '@kit.ArkTS';
import { KeyCode } from '@kit.InputKit';
import { common } from '@kit.AbilityKit';
import { Attachment, Channel, Gateway, GatewayFailure, Project, Status, Submission, Thread, Turn,
  loadHost, saveHost, validateHost } from '../model/Gateway';
import { Pending, TaskJournal, Watched, enableCompletionNotices, pickAttachment, publishCompletion } from '../model/TaskJournal';
import { DeviceSettings } from './DeviceSettings';
import { MessageBody } from './MessageBody';

const PAPER = '#F7F4EB';
const SURFACE = '#FFFCF4';
const INK = '#272D27';
const MUTED = '#5C655B';
const LINE = '#DFE2D5';
const GREEN = '#214C3B';
const MINT = '#E3EADC';
const RED = '#923F2D';

@Entry
@Component
struct Index {
  @State channel: Channel = 'dots';
  @State panel: string = 'chat';
  @State hostLabel: string = '';
  @State hostInput: string = '';
  @State tokenInput: string = '';
  @State status?: Status = undefined;
  @State thread: string = util.generateRandomUUID();
  @State title: string = '';
  @State turns: Turn[] = [];
  @State threads: Thread[] = [];
  @State draft: string = '';
  @State error: string = '';
  @State connectionError: string = '';
  @State sending: boolean = false;
  @State connecting: boolean = false;
  @State loading: boolean = false;
  @State foreground: boolean = true;
  @State pending?: Pending = undefined;
  @State attachment?: Attachment = undefined;
  @State projects: Project[] = [];
  @State project: string = 'default';
  @State allowWrite: boolean = false;
  @State notices: boolean = false;
  @State refreshError: string = '';
  @State clockTick: number = Date.now();
  private api?: Gateway;
  private scroll: Scroller = new Scroller();
  private poll: number = -1;
  private epoch: number = 0;
  private activeRead: number = 0;
  private polling: boolean = false;
  private needsRefresh: boolean = false;
  private journal?: TaskJournal;
  private watched: Watched[] = [];
  private retryAt: number = 0;
  private watching: boolean = false;
  private composerController: TextAreaController = new TextAreaController();
  private composing: boolean = false;
  private selectionStart: number = 0;
  private selectionEnd: number = 0;
  private dotsThread: string = this.thread;
  private codexThread: string = util.generateRandomUUID();

  aboutToAppear(): void {
    this.journal = new TaskJournal(this.getUIContext().getHostContext() as common.UIAbilityContext);
    this.restore();
  }

  onPageShow(): void {
    this.foreground = true;
    if (this.poll >= 0) {
      return;
    }
    this.poll = setInterval(() => {
      if (this.pending && !this.sending && Date.now() >= this.retryAt) {
        this.submitPending();
      }
      if (this.notices && this.watched.length) {
        this.checkNotices();
      }
      if (this.panel === 'chat' && !this.polling && this.needsRefresh) {
        this.clockTick = Date.now();
        this.polling = true;
        this.refresh().finally((): void => { this.polling = false; });
      }
    }, 1200);
    if (this.api) {
      this.refreshStatus();
      this.refresh();
      this.checkNotices();
    }
  }

  onPageHide(): void {
    this.foreground = false;
    clearInterval(this.poll);
    this.poll = -1;
  }

  onBackPress(): boolean {
    if (this.panel === 'chat') {
      return false;
    }
    this.panel = 'chat';
    this.needsRefresh = true;
    this.refresh();
    return true;
  }

  private label(): string {
    return this.channel === 'dots' ? 'Dots' : 'Codex';
  }

  private ready(): boolean {
    return this.status !== undefined && (this.channel === 'dots' ? this.status.dots : this.status.codex);
  }

  private detail(): string {
    if (!this.api) {
      return '未连接主机';
    }
    if (!this.status) {
      return '连接中断';
    }
    if (!this.ready()) {
      return this.channel === 'dots' ? '等待绑定 Dots' : '等待配置 Codex';
    }
    return '已连接';
  }

  private message(cause: Error): string {
    return cause.message || '连接失败，请核对地址或稍后再试';
  }

  private async restore(): Promise<void> {
    const initial = this.epoch;
    try {
      const host = await loadHost();
      if (host && initial === this.epoch && !this.connecting && !this.api) {
        this.api = new Gateway(host);
        this.hostLabel = host.origin;
        const saved = await this.journal?.load(host.origin);
        if (saved && initial === this.epoch && this.hostLabel === host.origin && !this.connecting) {
          this.channel = saved.channel;
          this.dotsThread = saved.dots;
          this.codexThread = saved.codex;
          this.pending = saved.pending;
          this.watched = saved.watched;
          this.notices = saved.notify;
          this.selectThread(this.channel === 'dots' ? this.dotsThread : this.codexThread);
        }
        if (await this.refreshStatus()) {
          if (saved) {
            await this.refresh();
            await this.checkNotices();
          } else {
            await this.openLatest();
          }
        }
      }
    } catch (cause) {
      this.error = this.message(cause as Error);
    }
  }

  private async refreshStatus(): Promise<boolean> {
    const api = this.api;
    if (!api) {
      return false;
    }
    try {
      const status = await api.status();
      if (api === this.api) {
        this.status = status;
        if (status.stream) {
          this.loadProjects(api);
        }
        return true;
      }
    } catch (cause) {
      if (api === this.api) {
        this.status = undefined;
        this.error = this.message(cause as Error);
      }
    }
    return false;
  }

  private saveJournal(): Promise<void> {
    return this.journal?.save({ origin: this.hostLabel, channel: this.channel, dots: this.dotsThread,
      codex: this.codexThread, pending: this.pending, watched: this.watched, notify: this.notices }) ?? Promise.resolve();
  }

  private async loadProjects(api: Gateway): Promise<void> {
    try {
      const items = await api.projects();
      if (api === this.api) {
        this.projects = items;
        if (!items.some((item: Project): boolean => item.id === this.project) && items.length) {
          this.project = items[0].id;
          this.allowWrite = false;
        }
      }
    } catch (_) {}
  }

  private async toggleNotices(): Promise<void> {
    try {
      this.notices = !this.notices && await enableCompletionNotices(this.getUIContext().getHostContext() as common.UIAbilityContext);
      if (!this.notices) {
        this.watched = [];
      }
      await this.saveJournal();
    } catch (_) {
      this.connectionError = '请在系统设置中允许 DotsCodex 发送通知。';
    }
  }

  private async checkNotices(): Promise<void> {
    const api = this.api;
    if (!api || !this.notices || this.watching || !this.watched.length) {
      return;
    }
    this.watching = true;
    try {
      for (const task of this.watched.slice()) {
        try {
          const result = await api.activity(task.channel, task.id);
          if (api !== this.api || !this.notices) {
            return;
          }
          if (result.state === 'completed' || result.state === 'failed' || result.state === 'cancelled') {
            this.watched = this.watched.filter((item: Watched): boolean => item.id !== task.id);
            await this.saveJournal();
            if (result.state !== 'cancelled') {
              const label = task.channel === 'dots' ? 'Dots' : 'Codex';
              await publishCompletion(task.id, label + (result.state === 'completed' ? ' 已完成' : ' 未完成'));
            }
          }
        } catch (cause) {
          if ((cause as GatewayFailure).status === 404 && api === this.api) {
            this.watched = this.watched.filter((item: Watched): boolean => item.id !== task.id);
            await this.saveJournal().catch((): void => {});
          }
        }
      }
    } finally {
      this.watching = false;
    }
  }

  private blankThread(): string {
    return util.generateRandomUUID();
  }

  private selectThread(id: string, title: string = '', showChat: boolean = true): void {
    this.epoch++;
    this.thread = id;
    if (this.channel === 'dots') {
      this.dotsThread = id;
    } else {
      this.codexThread = id;
    }
    this.title = title;
    this.turns = [];
    this.draft = '';
    this.composing = false;
    this.selectionStart = 0;
    this.selectionEnd = 0;
    this.attachment = undefined;
    this.error = '';
    this.refreshError = '';
    if (showChat) {
      this.panel = 'chat';
    }
    this.needsRefresh = true;
    this.saveJournal().catch((): void => {});
    this.refresh();
  }

  private switchChannel(channel: Channel): void {
    if (this.channel === channel || this.sending || this.connecting) {
      return;
    }
    this.channel = channel;
    this.selectThread(channel === 'dots' ? this.dotsThread : this.codexThread);
    this.refreshStatus();
  }

  private async openLatest(): Promise<void> {
    const api = this.api;
    const epoch = this.epoch;
    if (!api) {
      return;
    }
    try {
      const threads = await api.threads(this.channel);
      if (api === this.api && epoch === this.epoch && this.panel === 'chat' && !this.draft && threads.length) {
        this.selectThread(threads[0].id, threads[0].title);
      }
    } catch (cause) {
      if (api === this.api && epoch === this.epoch) {
        this.error = this.message(cause as Error);
      }
    }
  }

  private async refresh(): Promise<void> {
    const api = this.api;
    if (!api || this.panel !== 'chat') {
      return;
    }
    const epoch = this.epoch;
    const read = ++this.activeRead;
    try {
      const items = await api.turns(this.channel, this.thread);
      if (api !== this.api || epoch !== this.epoch || read !== this.activeRead) {
        return;
      }
      const last = this.turns[this.turns.length - 1];
      const updated = items[items.length - 1];
      if (this.refreshError && !this.status) {
        this.refreshStatus();
      }
      this.refreshError = '';
      this.needsRefresh = items.some((turn: Turn): boolean => this.active(turn.state)) || this.pending !== undefined;
      const pending = this.pending;
      if (pending && pending.channel === this.channel && pending.body.thread === this.thread &&
        !items.some((turn: Turn): boolean => turn.id === pending.body.id)) {
        items.push(this.pendingTurn(pending.body));
      }
      if (!this.title && items.length) {
        this.title = items[0].prompt.slice(0, 36);
      }
      if (items.length !== this.turns.length || items.some((turn: Turn, index: number) =>
        turn.state !== this.turns[index]?.state || turn.id !== this.turns[index]?.id ||
          turn.reply !== this.turns[index]?.reply)) {
        const atBottom = this.scroll.isAtEnd();
        this.turns = items;
        if (updated?.id !== last?.id || (atBottom && updated?.reply !== last?.reply)) {
          setTimeout((): void => { this.scroll.scrollEdge(Edge.Bottom); }, 50);
        }
      }
    } catch (cause) {
      if (api === this.api && epoch === this.epoch && read === this.activeRead) {
        this.needsRefresh = true;
        this.refreshError = '同步中断，正在重试。' + this.message(cause as Error);
        this.status = undefined;
      }
    }
  }

  private async history(): Promise<void> {
    this.panel = 'history';
    this.threads = [];
    this.error = '';
    const api = this.api;
    if (!api) {
      return;
    }
    this.loading = true;
    try {
      this.threads = await api.threads(this.channel);
    } catch (cause) {
      this.error = this.message(cause as Error);
    } finally {
      this.loading = false;
    }
  }

  private settings(): void {
    this.hostInput = this.hostLabel;
    this.tokenInput = '';
    this.connectionError = '';
    this.panel = 'settings';
  }

  private usesSavedHost(): boolean {
    return !!this.hostLabel && this.hostInput.trim().replace(/\/+$/, '') === this.hostLabel && !this.tokenInput.trim();
  }

  private hostStatus(): string {
    if (this.status) {
      return '主机已连接';
    }
    return this.hostLabel ? '已保存主机 · 待确认连接' : '主机未连接';
  }

  private async connect(): Promise<void> {
    this.connectionError = '';
    this.connecting = true;
    try {
      if (this.usesSavedHost() && this.api) {
        try {
          this.status = await this.api.status();
          this.error = '';
        } catch (cause) {
          this.status = undefined;
          throw new Error(this.message(cause as Error));
        }
        return;
      }
      const host = validateHost(this.hostInput, this.tokenInput);
      const api = new Gateway(host);
      const status = await api.status();
      await saveHost(host);
      const changedHost = this.hostLabel !== host.origin;
      this.api = api;
      this.status = status;
      this.hostLabel = host.origin;
      this.hostInput = host.origin;
      this.tokenInput = '';
      this.error = '';
      if (changedHost) {
        this.pending = undefined;
        this.watched = [];
        this.projects = [];
        this.project = 'default';
        this.allowWrite = false;
        this.dotsThread = this.blankThread();
        this.codexThread = this.blankThread();
        this.selectThread(this.channel === 'dots' ? this.dotsThread : this.codexThread, '', false);
      }
      if (status.stream) {
        this.loadProjects(api);
      }
    } catch (cause) {
      this.connectionError = this.message(cause as Error);
    } finally {
      this.connecting = false;
    }
  }

  private composerKey(event: KeyEvent): boolean {
    if (event.type !== KeyType.Down || this.composing ||
      (event.keyCode !== KeyCode.KEYCODE_ENTER && event.keyCode !== KeyCode.KEYCODE_NUMPAD_ENTER)) {
      return false;
    }
    if (event.getModifierKeyState?.(['Shift'])) {
      const start = Math.max(0, Math.min(this.selectionStart, this.draft.length));
      const end = Math.max(start, Math.min(this.selectionEnd, this.draft.length));
      if (this.draft.length - (end - start) < 3000) {
        this.draft = this.draft.slice(0, start) + '\n' + this.draft.slice(end);
        setTimeout((): void => { this.composerController.caretPosition(start + 1); }, 0);
      }
    } else {
      this.send();
    }
    event.stopPropagation();
    return true;
  }

  private async send(): Promise<void> {
    const draft = this.draft;
    const attachment = this.attachment;
    const prompt = draft.trim() || (attachment ? '请查看这个附件。' : '');
    if (!this.api || !prompt || !this.ready() || this.sending || this.pending) {
      return;
    }
    const body: Submission = { id: this.blankThread(), thread: this.thread, prompt: prompt, attachment: attachment,
      project: this.channel === 'codex' ? this.project : 'default', write: this.channel === 'codex' && this.allowWrite };
    this.pending = { channel: this.channel, body: body };
    this.retryAt = 0;
    this.sending = true;
    this.error = '';
    try {
      await this.saveJournal();
      this.turns = this.turns.concat([this.pendingTurn(body)]);
      if (this.draft === draft) {
        this.draft = '';
      }
      if (this.attachment === attachment) {
        this.attachment = undefined;
      }
      this.allowWrite = false;
      this.needsRefresh = true;
      setTimeout((): void => { this.scroll.scrollEdge(Edge.Bottom); }, 50);
    } catch (cause) {
      this.pending = undefined;
      this.error = '无法保存待发消息，请重试。';
    } finally {
      this.sending = false;
    }
    await this.submitPending();
  }

  private pendingTurn(body: Submission): Turn {
    return { id: body.id, prompt: body.prompt, state: 'submitting', created: Date.now(), reply: '',
      attachmentName: body.attachment?.name };
  }

  private async submitPending(): Promise<void> {
    const api = this.api;
    const pending = this.pending;
    if (!api || !pending || this.sending) {
      return;
    }
    this.sending = true;
    this.retryAt = Date.now() + 5000;
    try {
      await api.submit(pending.channel, pending.body);
      if (this.notices && !this.watched.some((item: Watched): boolean => item.id === pending.body.id)) {
        this.watched = this.watched.concat([{ channel: pending.channel, id: pending.body.id, thread: pending.body.thread }]);
      }
      this.pending = undefined;
      this.error = '';
      this.needsRefresh = true;
      this.turns = this.turns.map((item: Turn): Turn => {
        if (item.id === pending.body.id && item.state === 'submitting') {
          return { id: item.id, prompt: item.prompt, reply: '', state: 'queued', created: item.created,
            attachmentName: item.attachmentName };
        }
        return item;
      });
      await this.saveJournal().catch((): void => {});
      this.refresh();
    } catch (cause) {
      const failure = cause as GatewayFailure;
      const code = failure.status;
      if ((code >= 400 && code < 500 && code !== 429 && code !== 408) ||
        (code === 503 && failure.confirmed)) {
        this.pending = undefined;
        if (pending.channel === this.channel && pending.body.thread === this.thread) {
          if (!this.draft && !this.attachment) {
            this.draft = pending.body.prompt;
            this.attachment = pending.body.attachment;
          }
          this.turns = this.turns.filter((turn: Turn): boolean => turn.id !== pending.body.id);
        }
        this.error = this.message(cause as Error);
        await this.saveJournal().catch((): void => {});
      } else {
        this.error = '消息保留在待发队列，将使用同一任务编号重试。';
      }
    } finally {
      this.sending = false;
    }
  }

  private active(state: string): boolean {
    return state === 'queued' || state === 'running' || state === 'awaiting';
  }

  private async stopTask(id: string): Promise<void> {
    try {
      await this.api?.cancel(this.channel, id);
      await this.refresh();
    } catch (cause) {
      this.error = this.message(cause as Error);
    }
  }

  private async attach(): Promise<void> {
    const epoch = this.epoch;
    try {
      const item = await pickAttachment(this.getUIContext().getHostContext() as common.UIAbilityContext);
      if (item && epoch === this.epoch) {
        this.attachment = item;
      }
    } catch (cause) {
      this.error = this.message(cause as Error);
    }
  }

  private taskTiming(turn: Turn): string {
    if (!turn.started && !turn.finished) {
      return '';
    }
    const elapsed = Math.max(0, Math.floor(((turn.finished ?? this.clockTick) - turn.created) / 1000));
    return ' · ' + elapsed + ' 秒';
  }

  private stateLabel(state: string): string {
    switch (state) {
      case 'submitting': return '等待送达';
      case 'queued': return '已受理 · 排队中';
      case 'running': return this.channel === 'codex' ? 'Codex 执行中' : '正在交给 Dots';
      case 'awaiting': return '等待 Dots 回复';
      case 'failed': return '未完成';
      case 'cancelled': return '已停止';
      case 'completed': return this.label() + ' · 已完成';
      default: return this.label();
    }
  }

  @Builder headerButton(label: string, action: () => void) {
    Button(label)
      .fontSize(14).fontWeight(FontWeight.Medium).fontColor(INK).backgroundColor(SURFACE)
      .width(52).height(44).padding(0).border({ width: 1, color: LINE }).borderRadius(13)
      .enabled(!this.sending && !this.connecting).onClick(action)
  }

  @Builder header() {
    Row({ space: 8 }) {
      if (this.panel === 'chat') {
        this.headerButton('历史', () => this.history())
      } else {
        this.headerButton('返回', () => { this.panel = 'chat'; this.refresh(); })
      }
      Column({ space: 4 }) {
        Text(this.panel === 'settings' ? '设置' : this.panel === 'history' ? '会话历史' : this.label())
          .fontSize(21).fontWeight(FontWeight.Bold).fontColor(INK).maxLines(1)
        if (this.panel !== 'settings') {
          Text(this.panel === 'history' ? this.label() : this.detail()).fontSize(12).fontColor(MUTED).maxLines(1)
        }
      }.alignItems(HorizontalAlign.Start).layoutWeight(1)
      if (this.panel === 'chat') {
        this.headerButton('新建', () => this.selectThread(this.blankThread()))
        this.headerButton('设置', () => this.settings())
      }
    }.height(76).width('100%').padding({ left: 20, right: 20 })
  }

  @Builder welcome() {
    Column({ space: 13 }) {
      Text(this.channel === 'dots' ? '✳' : '›_')
        .fontSize(32).fontWeight(FontWeight.Medium).fontColor(GREEN)
        .width(70).height(70).textAlign(TextAlign.Center).borderRadius(22).backgroundColor(MINT)
        .accessibilityLevel('no')
      Text(this.channel === 'dots' ? '今天聊点什么？' : '今天想做什么？')
        .fontSize(31).fontWeight(FontWeight.Bold).fontColor(INK).textAlign(TextAlign.Center)
      Text(this.channel === 'dots' ? '给小 D 发一条消息。' : '让 Codex 查看项目、解释代码或分析测试结果。')
        .fontSize(15).fontColor(MUTED).textAlign(TextAlign.Center)
      if (!this.api) {
        Button('连接主机').backgroundColor(GREEN).fontColor(Color.White).height(44)
          .margin({ top: 8 }).onClick(() => this.settings())
      } else if (!this.ready()) {
        Button('检查连接').backgroundColor(GREEN).fontColor(Color.White).height(44)
          .margin({ top: 8 }).onClick(() => this.refreshStatus())
      }
    }.padding(24).justifyContent(FlexAlign.Center).width('100%').layoutWeight(1)
  }

  @Builder conversation() {
    Scroll(this.scroll) {
      Column({ space: 21 }) {
        if (this.title) {
          Text(this.title).fontSize(13).fontColor(MUTED).maxLines(1).textOverflow({ overflow: TextOverflow.Ellipsis })
        }
        ForEach(this.turns, (turn: Turn) => {
          Column({ space: 13 }) {
            Row() {
              Text(turn.prompt + (turn.attachmentName ? '\n附件 · ' + turn.attachmentName : ''))
                .fontSize(16).fontColor(INK).lineHeight(24).padding(13)
                .constraintSize({ maxWidth: '85%' }).backgroundColor(MINT).borderRadius(15)
                .copyOption(CopyOptions.LocalDevice)
            }.width('100%').justifyContent(FlexAlign.End)
            Column({ space: 7 }) {
              Row() {
                Text(this.stateLabel(turn.state) + this.taskTiming(turn)).fontSize(12).fontWeight(FontWeight.Medium)
                  .fontColor(turn.state === 'failed' ? RED : GREEN).layoutWeight(1)
                if (this.active(turn.state)) {
                  Button(this.channel === 'dots' && turn.state !== 'queued' ? '停止接收' : '停止')
                    .height(32).fontSize(12).fontColor(GREEN).backgroundColor(MINT)
                    .onClick(() => this.stopTask(turn.id))
                }
              }.width('100%')
              if (turn.reply) {
                MessageBody({ content: turn.reply })
              } else if (this.active(turn.state) || turn.state === 'submitting') {
                LoadingProgress().width(23).height(23).color(GREEN)
              }
            }.alignItems(HorizontalAlign.Start).width('100%').padding(14)
              .backgroundColor(SURFACE).borderRadius(15).border({ width: 1, color: LINE })
          }.width('100%')
        }, (turn: Turn) => turn.id + ':' + turn.state + ':' + turn.reply.length)
      }.width('100%').padding({ left: 20, right: 20, top: 10, bottom: 16 })
        .alignItems(HorizontalAlign.Start)
    }.width('100%').layoutWeight(1).scrollBar(BarState.Off)
  }

  @Builder composer() {
    Row({ space: 8 }) {
      if (this.ready() && (this.channel === 'dots' || this.status?.stream)) {
        Button('附件').fontSize(12).fontColor(GREEN).backgroundColor(MINT).width(44).height(42).padding(0)
          .enabled(!this.sending && !this.pending).onClick(() => this.attach())
      }
      TextArea({ placeholder: this.channel === 'dots' ? '给小 D 发消息…' : '交给 Codex 一个任务…',
        text: this.draft, controller: this.composerController })
        .layoutWeight(1).fontSize(16).fontColor(INK).placeholderColor(MUTED).maxLength(3000)
        .height(54).backgroundColor(Color.Transparent).enabled(this.ready())
        .accessibilityText('消息内容').enterKeyType(EnterKeyType.Send)
        .onChange((text: string, preview?: PreviewText): void => {
          this.draft = text;
          this.composing = (preview?.value.length ?? 0) > 0;
        })
        .onTextSelectionChange((start: number, end: number): void => {
          this.selectionStart = start;
          this.selectionEnd = end;
        })
        .onKeyPreIme((event: KeyEvent): boolean => this.composerKey(event))
        .onSubmit((_enterKey: EnterKeyType): void => { this.send(); })
      Button(this.sending ? '发送中' : '发送')
        .fontSize(14).fontWeight(FontWeight.Medium).backgroundColor(this.ready() && this.draft.trim() ? GREEN : MINT)
        .fontColor(this.ready() && this.draft.trim() ? Color.White : MUTED)
        .width(64).height(45).padding(0).borderRadius(14)
        .accessibilityText(this.sending ? '发送中' : '发送')
        .enabled(this.ready() && (!!this.draft.trim() || !!this.attachment) && !this.sending && !this.pending)
        .onClick(() => this.send())
    }.width('100%').padding({ left: 4, right: 6 }).backgroundColor(SURFACE)
      .border({ width: 1, color: LINE }).borderRadius(18)
  }

  @Builder tab(channel: Channel, name: string, mark: string) {
    Button(mark + '  ' + name)
      .layoutWeight(1).height(46).borderRadius(14).fontSize(15)
      .fontWeight(this.channel === channel ? FontWeight.Bold : FontWeight.Medium)
      .fontColor(this.channel === channel ? GREEN : MUTED)
      .backgroundColor(this.channel === channel ? MINT : PAPER)
      .accessibilityText(name).accessibilitySelected(this.channel === channel)
      .enabled(!this.sending).onClick(() => this.switchChannel(channel))
  }

  @Builder settingsPane() {
    Scroll() {
      Column({ space: 12 }) {
        Text('主机连接').fontSize(25).fontWeight(FontWeight.Bold).fontColor(INK)
        Column({ space: 9 }) {
          Text(this.hostStatus()).fontSize(17).fontWeight(FontWeight.Bold).fontColor(this.status ? GREEN : INK)
          Row({ space: 16 }) {
            Text('Codex · ' + (this.status ? (this.status.codex ? '可用' : '待配置') : '待确认'))
              .fontSize(13).fontColor(this.status?.codex ? GREEN : MUTED)
            Text('Dots · ' + (this.status ? (this.status.dots ? '可用' : '待绑定') : '待确认'))
              .fontSize(13).fontColor(this.status?.dots ? GREEN : MUTED)
          }
          if (this.status && !this.status.dots) {
            Text(this.status.dotsConfigured ? 'Dots 订阅缺失或已到期，请在 ChatGPT 重新订阅。' :
              'Dots 需要在 ChatGPT 绑定手机专用插件和订阅。').fontSize(13).fontColor(MUTED).lineHeight(19)
          }
        }.width('100%').alignItems(HorizontalAlign.Start).padding(13)
          .backgroundColor(SURFACE).borderRadius(14).border({ width: 1, color: LINE })
        Text('主机地址').fontSize(13).fontColor(INK).margin({ top: 8 })
        TextInput({ text: this.hostInput, placeholder: 'https://chat.example.com' })
          .height(52).backgroundColor(SURFACE).inputFilter('[^\\s]')
          .accessibilityText('主机地址').onChange((value: string) => { this.hostInput = value; })
        Text('主机口令').fontSize(13).fontColor(INK)
        TextInput({ text: this.tokenInput, placeholder: this.usesSavedHost() ? '已保存主机口令' : '输入手机端口令' })
          .type(InputType.Password).height(52).backgroundColor(SURFACE)
          .accessibilityText('主机口令').onChange((value: string) => { this.tokenInput = value; })
        if (this.connectionError) {
          Text(this.connectionError).fontSize(14).fontColor(RED)
        }
        Button(this.connecting ? '检查中…' : (this.usesSavedHost() ? '检查连接' : '连接并保存')).width('100%').height(46)
          .backgroundColor(GREEN).fontColor(Color.White).enabled(!this.connecting).onClick(() => this.connect())
        Row({ space: 8 }) {
          Column({ space: 4 }) {
            Text('任务完成通知').fontSize(16).fontWeight(FontWeight.Bold).fontColor(INK)
            Text('App 同步到结果时提醒').fontSize(12).fontColor(MUTED)
          }.layoutWeight(1).alignItems(HorizontalAlign.Start)
          Toggle({ type: ToggleType.Switch, isOn: this.notices }).onChange(() => this.toggleNotices())
        }.width('100%').padding(12).backgroundColor(SURFACE).borderRadius(12)
        DeviceSettings({ foreground: this.foreground }).margin({ top: 12 })
      }.width('100%').alignItems(HorizontalAlign.Start).padding(20)
    }.width('100%').layoutWeight(1).align(Alignment.Top).scrollBar(BarState.Off)
  }

  @Builder historyPane() {
    Scroll() {
      Column({ space: 9 }) {
        Button('＋ 新建会话').height(48).width('100%').fontColor(GREEN).backgroundColor(MINT)
          .onClick(() => this.selectThread(this.blankThread()))
        if (this.loading) {
          LoadingProgress().width(28).height(28).color(GREEN).margin(12)
        } else if (this.error) {
          Text(this.error).fontSize(14).fontColor(RED)
          Button('刷新').backgroundColor(MINT).fontColor(GREEN).onClick(() => this.history())
        } else if (!this.threads.length) {
          Text('还没有会话。').fontSize(15).fontColor(MUTED).padding(12)
        }
        ForEach(this.threads, (thread: Thread) => {
          Button() {
            Column({ space: 6 }) {
              Text(thread.title).fontSize(16).fontColor(INK).maxLines(1)
                .textOverflow({ overflow: TextOverflow.Ellipsis })
              Text(new Date(thread.created).toLocaleDateString()).fontSize(12).fontColor(MUTED)
            }.width('100%').alignItems(HorizontalAlign.Start).padding(12)
          }.width('100%').height(65).backgroundColor(SURFACE).borderRadius(14)
            .onClick(() => this.selectThread(thread.id, thread.title))
        }, (thread: Thread) => thread.id)
      }.width('100%').alignItems(HorizontalAlign.Start).padding(20)
    }.width('100%').layoutWeight(1).align(Alignment.Top)
  }

  build() {
    Column() {
      this.header()
      if (this.panel === 'settings') {
        this.settingsPane()
      } else if (this.panel === 'history') {
        this.historyPane()
      } else {
        if (this.turns.length) {
          this.conversation()
        } else {
          this.welcome()
        }
        Column({ space: 8 }) {
          if (this.channel === 'codex' && this.projects.length) {
            Select(this.projects.map((item: Project): SelectOption => ({ value: item.name })))
              .selected(this.projects.findIndex((item: Project): boolean => item.id === this.project))
              .onSelect((index: number): void => {
                this.project = this.projects[index].id;
                this.allowWrite = false;
              }).enabled(!this.sending && !this.pending)
            if (this.projects.some((item: Project): boolean => item.id === this.project && item.write)) {
              Row() {
                Text('授权下一条任务写入项目').fontSize(13).fontColor(INK).layoutWeight(1)
                Toggle({ type: ToggleType.Switch, isOn: this.allowWrite }).onChange((value: boolean) => {
                  this.allowWrite = value;
                })
              }.width('100%')
            }
          }
          if (this.error) {
            Text(this.error).fontSize(13).fontColor(RED).width('100%')
              .onClick(() => { this.error = ''; this.refreshStatus(); this.refresh(); })
          }
          if (this.refreshError) {
            Text(this.refreshError).fontSize(13).fontColor(RED).width('100%')
          }
          if (this.attachment) {
            Row() {
              Text(this.attachment.name).fontSize(13).fontColor(GREEN).layoutWeight(1).maxLines(1)
              Button('移除').fontSize(12).height(30).backgroundColor(MINT).fontColor(GREEN)
                .onClick(() => { this.attachment = undefined; })
            }.width('100%')
          }
          this.composer()
          Row({ space: 10 }) {
            this.tab('dots', 'Dots', '✳')
            this.tab('codex', 'Codex', '›_')
          }.width('100%')
        }.width('100%').padding({ left: 20, right: 20, bottom: 12 })
      }
    }.width('100%').height('100%').backgroundColor(PAPER)
  }
}
