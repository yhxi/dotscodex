import { UIAbility } from '@kit.AbilityKit';
import { window } from '@kit.ArkUI';

export default class EntryAbility extends UIAbility {
  onWindowStageCreate(stage: window.WindowStage): void {
    stage.loadContent('pages/Index');
    stage.getMainWindow().then((main: window.Window): Promise<void> => {
      return main.setWindowSystemBarProperties({
        statusBarColor: '#F7F4EB',
        statusBarContentColor: '#272D27'
      });
    }).catch(() => {});
  }
}
