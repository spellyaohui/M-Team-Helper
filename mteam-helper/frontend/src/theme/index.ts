import { theme, type ThemeConfig } from 'antd';

/** 只保留一份种子色。亮色和暗色由算法推导，组件里不再各写一套颜色。 */
export const themeSeed: ThemeConfig['token'] = {
  colorPrimary: '#3b82f6',
  borderRadius: 12,
  fontFamily: '-apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, "Noto Sans", sans-serif',
};

const sharedComponents: ThemeConfig['components'] = {
  Card: { paddingLG: 24 },
  Button: { controlHeight: 36 },
  Table: { borderRadiusLG: 12 },
  Menu: { itemBorderRadius: 8, itemMarginInline: 8 },
};

export function appTheme(isDark: boolean): ThemeConfig {
  return {
    cssVar: { key: 'mteam' },
    algorithm: isDark ? theme.darkAlgorithm : theme.defaultAlgorithm,
    token: themeSeed,
    components: sharedComponents,
  };
}
