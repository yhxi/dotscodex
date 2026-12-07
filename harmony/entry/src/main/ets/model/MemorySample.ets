import { hidebug } from '@kit.PerformanceAnalysisKit';

@Concurrent
export function sampleProcessPss(): number {
  return Number(hidebug.getPss());
}
