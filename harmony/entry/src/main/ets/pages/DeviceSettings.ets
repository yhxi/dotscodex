import { bundleManager, common, wantConstant } from '@kit.AbilityKit';
import { taskpool } from '@kit.ArkTS';
import { fileIo as fs, fileUri, picker } from '@kit.CoreFileKit';
import { AppRelease, RELEASES_PAGE, checkAppUpdate, compareVersions, downloadHap, downloadedHap } from '../model/AppUpdate';
import { sampleProcessPss } from '../model/MemorySample';

const INK = '#272D27';
const GREEN = '#214C3B';
const MUTED = '#5C655B';
const MINT = '#E3EADC';
const SURFACE = '#FFFCF4';
const LINE = '#DFE2D5';

@Component
export struct DeviceSettings {
  @Prop @Watch('syncSampler') foreground: boolean = true;
  @State version: string = '';
  @State release?: AppRelease = undefined;
  @State updateMessage: string = '';
  @State checking: boolean = false;
  @State downloading: boolean = false;
  @State progress: number = 0;
  @State localPath: string = '';
  @State exporting: boolean = false;
  @State memory: number = 0;
  @State memoryUnavailable: boolean = false;
  private visible: boolean = false;
  private sampling: boolean = false;
  private sampleTimer: number = -1;

  aboutToAppear(): void {
    this.visible = true;
    try {
      this.version = bundleManager.getBundleInfoForSelfSync(bundleManager.BundleFlag.GET_BUNDLE_INFO_DEFAULT).versionName;
    } catch (_) {}
    this.syncSampler();
  }

  aboutToDisappear(): void {
    this.visible = false;
    this.syncSampler();
  }

  private syncSampler(): void {
    if (this.visible && this.foreground) {
      if (this.sampleTimer < 0) {
        this.readMemory();
        this.sampleTimer = setInterval((): void => { this.readMemory(); }, 5000);
      }
    } else if (this.sampleTimer >= 0) {
      clearInterval(this.sampleTimer);
      this.sampleTimer = -1;
    }
  }

  private async readMemory(): Promise<void> {
    if (this.sampling) {
      return;
    }
    this.sampling = true;
    try {
      const value = await taskpool.execute(sampleProcessPss) as number;
      if (this.visible && this.foreground) {
        this.memory = Number.isFinite(value) && value > 0 ? value : 0;
        this.memoryUnavailable = this.memory === 0;
      }
    } catch (_) {
      if (this.visible && this.foreground) {
        this.memory = 0;
        this.memoryUnavailable = true;
      }
    } finally {
      this.sampling = false;
    }
  }

  private context(): common.UIAbilityContext {
    return this.getUIContext().getHostContext() as common.UIAbilityContext;
  }

  private async check(): Promise<void> {
    if (this.checking || this.downloading || this.exporting) {
      return;
    }
    this.checking = true;
    this.updateMessage = '正在检查 GitHub Releases…';
    this.release = undefined;
    this.localPath = '';
    try {
      const release = await checkAppUpdate();
      if (!release) {
        this.updateMessage = 'GitHub 还没有发布鸿蒙安装包。';
      } else if (this.version && compareVersions(release.version, this.version) <= 0) {
        this.updateMessage = '当前已是最新版本 v' + this.version + '。';
      } else {
        const path = await downloadedHap(this.context(), release);
        this.release = release;
        this.localPath = path;
        this.updateMessage = path ? '安装包已下载，可以打开交给签名工具。' : '';
      }
    } catch (error) {
      this.updateMessage = (error as Error).message || '检查更新失败，请重试。';
    } finally {
      this.checking = false;
    }
  }

  private async download(): Promise<void> {
    const release = this.release;
    if (!release || this.downloading || this.exporting) {
      return;
    }
    this.downloading = true;
    this.progress = 0;
    this.updateMessage = '';
    try {
      this.localPath = await downloadHap(this.context(), release, (value: number): void => {
        this.progress = value;
      });
      this.updateMessage = '安装包已下载，可以打开交给签名工具。';
    } catch (error) {
      this.updateMessage = (error as Error).message || '下载失败，请重试。';
    } finally {
      this.downloading = false;
    }
  }

  private async usePackage(save: boolean): Promise<void> {
    const release = this.release;
    if (!release || !this.localPath || this.exporting) {
      return;
    }
    this.exporting = true;
    try {
      const context = this.context();
      const path = await downloadedHap(context, release);
      if (!path) {
        this.localPath = '';
        this.updateMessage = '下载缓存已失效，请重新下载。';
        return;
      }
      if (!save) {
        await context.startAbility({
          action: 'ohos.want.action.viewData',
          uri: fileUri.getUriFromPath(path),
          type: 'application/octet-stream',
          flags: wantConstant.Flags.FLAG_AUTH_READ_URI_PERMISSION
        });
        return;
      }
      const options = new picker.DocumentSaveOptions();
      options.newFileNames = [release.name];
      const files = await new picker.DocumentViewPicker(context).save(options);
      if (files.length) {
        const destination = await fs.open(files[0], fs.OpenMode.WRITE_ONLY | fs.OpenMode.TRUNC);
        try {
          await fs.copyFile(path, destination.fd);
        } finally {
          await fs.close(destination);
        }
        this.updateMessage = '安装包已保存到所选位置。';
      }
    } catch (_) {
      this.updateMessage = save ? '未能保存安装包，请重试。' : '系统未能打开 HAP，可先保存到文件，再用签名工具打开。';
    } finally {
      this.exporting = false;
    }
  }

  private async openGitHub(): Promise<void> {
    try {
      await this.context().startAbility({
        action: 'ohos.want.action.viewData',
        uri: RELEASES_PAGE
      });
    } catch (_) {
      this.updateMessage = '无法打开 GitHub 发布页。';
    }
  }

  @Builder updateButton() {
    Button({ type: ButtonType.Normal }) {
      Row({ space: 12 }) {
        Text('↻').fontSize(28).fontColor(GREEN).width(45).height(45)
          .textAlign(TextAlign.Center).borderRadius(13).backgroundColor(MINT)
        Column({ space: 4 }) {
          Text(this.checking ? '检查中…' : '检查更新').fontSize(17).fontWeight(FontWeight.Bold).fontColor(INK)
          Text('查看 GitHub 上的最新鸿蒙版本').fontSize(13).fontColor(MUTED)
        }.alignItems(HorizontalAlign.Start).layoutWeight(1)
        Text('›').fontSize(26).fontColor(GREEN).accessibilityLevel('no')
      }.width('100%').padding(12)
    }.width('100%').backgroundColor(SURFACE).borderRadius(17).border({ width: 1, color: LINE })
      .enabled(!this.checking && !this.downloading && !this.exporting).onClick(() => this.check())
  }

  @Builder releaseActions(release: AppRelease) {
    Column({ space: 10 }) {
      Text('新版本 v' + release.version).fontSize(18).fontWeight(FontWeight.Bold).fontColor(INK)
      if (release.notes) {
        Text(release.notes).fontSize(14).fontColor(MUTED).lineHeight(21).copyOption(CopyOptions.LocalDevice)
      }
      if (this.downloading) {
        Row({ space: 10 }) {
          Progress({ value: this.progress, total: 100 }).layoutWeight(1).color(GREEN)
          Text(this.progress + '%').fontSize(13).fontColor(GREEN)
        }.width('100%')
      } else if (this.localPath) {
        Row({ space: 8 }) {
          Button('打开 HAP').layoutWeight(1).height(44).backgroundColor(GREEN)
            .enabled(!this.exporting).onClick(() => this.usePackage(false))
          Button('保存到文件').layoutWeight(1).height(44).backgroundColor(MINT).fontColor(GREEN)
            .enabled(!this.exporting).onClick(() => this.usePackage(true))
        }.width('100%')
      } else {
        Button('下载未签名 HAP').width('100%').height(44).backgroundColor(GREEN)
          .onClick(() => this.download())
      }
    }.width('100%').alignItems(HorizontalAlign.Start)
  }

  build() {
    Column({ space: 10 }) {
      Text('应用').fontSize(19).fontWeight(FontWeight.Bold).fontColor(INK)
      this.updateButton()
      if (this.release || this.updateMessage) {
        Column({ space: 9 }) {
          if (this.release) {
            this.releaseActions(this.release)
          }
          if (this.updateMessage) {
            Text(this.updateMessage).fontSize(13).fontColor(MUTED).lineHeight(19)
          }
          Button('GitHub 发布页').fontSize(13).height(40).backgroundColor(Color.Transparent).fontColor(GREEN)
            .onClick(() => this.openGitHub())
        }.width('100%').alignItems(HorizontalAlign.Start).padding(13)
          .backgroundColor(SURFACE).borderRadius(17).border({ width: 1, color: LINE })
      }
      Row({ space: 12 }) {
        Column({ space: 4 }) {
          Text('内存占用').fontSize(17).fontWeight(FontWeight.Bold).fontColor(INK)
          Text('本机 App 进程 · PSS（含交换）').fontSize(13).fontColor(MUTED)
        }.layoutWeight(1).alignItems(HorizontalAlign.Start)
        Text(this.memory > 0 ? (this.memory / 1024).toFixed(1) + ' MB' :
          (this.memoryUnavailable ? '暂不可用' : '采样中…'))
          .fontSize(17).fontWeight(FontWeight.Medium).fontColor(GREEN)
      }.width('100%').padding(14).backgroundColor(SURFACE).borderRadius(17).border({ width: 1, color: LINE })
      if (this.version) {
        Text('当前版本 v' + this.version).fontSize(12).fontColor(MUTED)
      }
    }.alignItems(HorizontalAlign.Start).width('100%')
  }
}
