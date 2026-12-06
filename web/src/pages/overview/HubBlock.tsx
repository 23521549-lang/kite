import type { KeyboardEvent, ReactNode } from 'react'
import { Card, Group, Text } from '@mantine/core'

// Shared Card shell for the hub blocks on the Overview page.
// A block with `onClick` is clickable (`clickable` class + pointer cursor);
// a block without a target renders plain, never pretending to be clickable.
// `linkLabel` + `onLinkClick` render the demo's header link on the right
// ("Mở Chat ›", "Chi tiết ›", …); the link stops propagation so it never
// double-fires the block's own `onClick`. The link is a real `<a href>`
// (lane o7-keyboard): a plain Text with onClick is not a Tab stop, so
// keyboard users could never reach it. `linkHref` carries the same
// destination `onLinkClick` navigates to; the click handler prevents the
// full-page load and routes through the SPA instead. Enter activates the
// anchor natively; Space is handled explicitly (anchors scroll on Space)
// so both keys activate, matching the clickable blocks around it.
// A clickable block is also keyboard-operable (role + Enter/Space): the
// demo's stat cards are real `<button>`s, these Cards are not.
export default function HubBlock({
  title,
  onClick,
  linkLabel,
  linkHref,
  onLinkClick,
  className,
  children,
}: {
  title: string
  onClick?: () => void
  linkLabel?: string
  linkHref?: string
  onLinkClick?: () => void
  className?: string
  children: ReactNode
}) {
  const cls = [className, onClick ? 'clickable' : ''].filter(Boolean).join(' ') || undefined
  return (
    <Card
      withBorder
      className={cls}
      onClick={onClick}
      role={onClick ? 'button' : undefined}
      tabIndex={onClick ? 0 : undefined}
      onKeyDown={
        onClick
          ? (e: KeyboardEvent) => {
              if (e.key === 'Enter' || e.key === ' ') {
                e.preventDefault()
                onClick()
              }
            }
          : undefined
      }
    >
      <Group justify="space-between" align="center" wrap="nowrap" mb={6}>
        <Text fw={600}>{title}</Text>
        {linkLabel && onLinkClick ? (
          <Text
            component="a"
            href={linkHref ?? '#'}
            className="ov-block-link"
            onClick={(e) => {
              e.preventDefault()
              e.stopPropagation()
              onLinkClick()
            }}
            onKeyDown={(e: KeyboardEvent) => {
              // Keep Enter/Space from bubbling into a clickable block's own
              // key handler (it would navigate before the link's click).
              if (e.key === 'Enter') {
                e.stopPropagation()
              } else if (e.key === ' ') {
                e.preventDefault()
                e.stopPropagation()
                onLinkClick()
              }
            }}
          >
            {linkLabel} ›
          </Text>
        ) : null}
      </Group>
      {children}
    </Card>
  )
}
