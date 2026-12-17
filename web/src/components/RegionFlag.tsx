import { MapPin } from 'lucide-react'
import {
  AE,
  AU,
  BR,
  CN,
  DE,
  GB,
  HK,
  ID,
  IN,
  JP,
  KR,
  MO,
  MX,
  MY,
  PH,
  SA,
  SG,
  TH,
  US,
} from 'country-flag-icons/string/3x2'
import { regionCountry, type CountryCode } from '../regions'

function svgDataUrl(svg: string): string {
  return `data:image/svg+xml;charset=utf-8,${encodeURIComponent(svg)}`
}

const FLAG_SRC: Record<CountryCode, string> = {
  AE: svgDataUrl(AE),
  AU: svgDataUrl(AU),
  BR: svgDataUrl(BR),
  CN: svgDataUrl(CN),
  DE: svgDataUrl(DE),
  GB: svgDataUrl(GB),
  HK: svgDataUrl(HK),
  ID: svgDataUrl(ID),
  IN: svgDataUrl(IN),
  JP: svgDataUrl(JP),
  KR: svgDataUrl(KR),
  MO: svgDataUrl(MO),
  MX: svgDataUrl(MX),
  MY: svgDataUrl(MY),
  PH: svgDataUrl(PH),
  SA: svgDataUrl(SA),
  SG: svgDataUrl(SG),
  TH: svgDataUrl(TH),
  US: svgDataUrl(US),
}

/**
 * 地域国家/地区旗帜图标。
 *
 * 使用按需打包的 3:2 矢量 SVG（data URL + <img>）：
 * - 跨平台一致：Windows 不渲染国旗 Emoji（会把 🇭🇰 显示成字母 HK），矢量图在各系统下都清晰；
 * - 零 ID 冲突：同页多张相同地域卡片互不干扰 SVG <defs>/<clipPath>；
 * - 零外链依赖：随前端一起打进静态产物，离线 / 自托管完全可用；
 * - 未知或未填地域自动回退为定位图标。
 */
export function RegionFlag({
  regionId,
  size = 15,
}: {
  regionId?: string | null
  /** 旗帜宽度（px），高度按 3:2 比例计算 */
  size?: number
}) {
  const code = regionCountry(regionId)
  if (!code) {
    return <MapPin size={Math.max(11, Math.round(size * 0.75))} className="region-pin" aria-hidden />
  }
  const height = Math.round((size * 2) / 3)
  return (
    <img
      src={FLAG_SRC[code]}
      width={size}
      height={height}
      alt=""
      aria-hidden="true"
      draggable={false}
      className="region-flag"
    />
  )
}
