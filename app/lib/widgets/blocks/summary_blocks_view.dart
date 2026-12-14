import 'package:flutter/material.dart';
import 'package:flutter_markdown/flutter_markdown.dart';

import 'package:echobox_app/core/utils/link_launcher.dart';

/// Renders EchoBox's versioned structured JSON summary blocks as native visual cards.
class SummaryBlocksView extends StatelessWidget {
  final Map<String, dynamic> summaryBlocks;
  final String? fallbackBvid;

  const SummaryBlocksView({
    super.key,
    required this.summaryBlocks,
    this.fallbackBvid,
  });

  @override
  Widget build(BuildContext context) {
    final tldr = (summaryBlocks['tldr'] as String? ?? '').trim();
    final rawBlocks = summaryBlocks['blocks'] as List<dynamic>? ?? [];

    return Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: [
        if (tldr.isNotEmpty) ...[
          _TldrCard(text: tldr),
          const SizedBox(height: 12),
        ],
        ...rawBlocks.map((entry) {
          if (entry is! Map<String, dynamic>) return const SizedBox.shrink();
          return Padding(
            padding: const EdgeInsets.only(bottom: 12),
            child: _buildBlock(context, entry),
          );
        }),
      ],
    );
  }

  Widget _buildBlock(BuildContext context, Map<String, dynamic> block) {
    final type = block['type'] as String? ?? '';
    switch (type) {
      case 'key_points':
        return _KeyPointsCard(block: block);
      case 'timeline':
        return _TimelineCard(block: block, fallbackBvid: fallbackBvid);
      case 'comments_insight':
        return _CommentsInsightCard(block: block);
      case 'entities':
        return _EntitiesCard(block: block);
      case 'note_highlight':
        return _NoteHighlightCard(block: block);
      case 'markdown_fallback':
      default:
        return _MarkdownFallbackCard(block: block);
    }
  }
}

class _TldrCard extends StatelessWidget {
  final String text;
  const _TldrCard({required this.text});

  @override
  Widget build(BuildContext context) {
    return Container(
      padding: const EdgeInsets.all(16),
      decoration: BoxDecoration(
        color: const Color(0xFFEFF6FF),
        borderRadius: BorderRadius.circular(16),
        border: Border.all(color: const Color(0xFFBFDBFE)),
      ),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          const Row(
            children: [
              Icon(Icons.bolt_rounded, size: 18, color: Color(0xFF2563EB)),
              SizedBox(width: 6),
              Text(
                '一句话省流',
                style: TextStyle(
                  fontSize: 13,
                  fontWeight: FontWeight.w700,
                  color: Color(0xFF1D4ED8),
                ),
              ),
            ],
          ),
          const SizedBox(height: 8),
          SelectableText(
            text,
            style: const TextStyle(
              fontSize: 15,
              height: 1.55,
              color: Color(0xFF1E3A8A),
              fontWeight: FontWeight.w500,
            ),
          ),
        ],
      ),
    );
  }
}

class _KeyPointsCard extends StatelessWidget {
  final Map<String, dynamic> block;
  const _KeyPointsCard({required this.block});

  @override
  Widget build(BuildContext context) {
    final title = block['title'] as String? ?? '核心要点';
    final items = (block['items'] as List<dynamic>? ?? []).map((e) => e.toString()).toList();
    if (items.isEmpty) return const SizedBox.shrink();

    return Card(
      child: Padding(
        padding: const EdgeInsets.all(16),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Row(
              children: [
                const Icon(Icons.checklist_rounded, size: 18, color: Color(0xFF059669)),
                const SizedBox(width: 6),
                Text(
                  title,
                  style: const TextStyle(fontSize: 14, fontWeight: FontWeight.w700),
                ),
              ],
            ),
            const SizedBox(height: 10),
            ...items.asMap().entries.map(
                  (entry) => Padding(
                    padding: const EdgeInsets.only(bottom: 8),
                    child: Row(
                      crossAxisAlignment: CrossAxisAlignment.start,
                      children: [
                        Container(
                          width: 20,
                          height: 20,
                          margin: const EdgeInsets.only(top: 2, right: 10),
                          alignment: Alignment.center,
                          decoration: BoxDecoration(
                            color: const Color(0xFFD1FAE5),
                            borderRadius: BorderRadius.circular(6),
                          ),
                          child: Text(
                            '${entry.key + 1}',
                            style: const TextStyle(
                              fontSize: 11,
                              fontWeight: FontWeight.w700,
                              color: Color(0xFF047857),
                            ),
                          ),
                        ),
                        Expanded(
                          child: SelectableText(
                            entry.value,
                            style: const TextStyle(fontSize: 14, height: 1.5),
                          ),
                        ),
                      ],
                    ),
                  ),
                ),
          ],
        ),
      ),
    );
  }
}

class _TimelineCard extends StatelessWidget {
  final Map<String, dynamic> block;
  final String? fallbackBvid;

  const _TimelineCard({required this.block, this.fallbackBvid});

  @override
  Widget build(BuildContext context) {
    final title = block['title'] as String? ?? '视频章节大纲';
    final bvid = (block['bvid'] as String?) ?? fallbackBvid;
    final items = block['items'] as List<dynamic>? ?? [];
    if (items.isEmpty) return const SizedBox.shrink();

    return Card(
      child: Padding(
        padding: const EdgeInsets.all(16),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Row(
              children: [
                const Icon(Icons.play_circle_outline_rounded, size: 18, color: Color(0xFFFB7299)),
                const SizedBox(width: 6),
                Expanded(
                  child: Text(
                    title,
                    style: const TextStyle(fontSize: 14, fontWeight: FontWeight.w700),
                  ),
                ),
                if (bvid != null && bvid.isNotEmpty)
                  const Text(
                    '点击空降',
                    style: TextStyle(fontSize: 11, color: Color(0xFFFB7299)),
                  ),
              ],
            ),
            const SizedBox(height: 10),
            ...items.map((raw) {
              if (raw is! Map<String, dynamic>) return const SizedBox.shrink();
              final timeSec = (raw['time_sec'] as num?)?.toInt() ?? 0;
              final timeLabel = raw['time_label'] as String? ?? '00:00';
              final summary = raw['summary'] as String? ?? '';
              return Padding(
                padding: const EdgeInsets.only(bottom: 10),
                child: InkWell(
                  borderRadius: BorderRadius.circular(10),
                  onTap: bvid != null && bvid.isNotEmpty
                      ? () => LinkLauncher.openBilibiliAt(bvid, timeSec)
                      : null,
                  child: Padding(
                    padding: const EdgeInsets.symmetric(vertical: 4, horizontal: 2),
                    child: Row(
                      crossAxisAlignment: CrossAxisAlignment.start,
                      children: [
                        Container(
                          padding: const EdgeInsets.symmetric(horizontal: 8, vertical: 3),
                          margin: const EdgeInsets.only(right: 10, top: 1),
                          decoration: BoxDecoration(
                            color: const Color(0xFFFDF2F8),
                            borderRadius: BorderRadius.circular(8),
                            border: Border.all(color: const Color(0xFFFBCFE8)),
                          ),
                          child: Text(
                            timeLabel,
                            style: const TextStyle(
                              fontSize: 12,
                              fontWeight: FontWeight.w700,
                              color: Color(0xFFDB2777),
                            ),
                          ),
                        ),
                        Expanded(
                          child: Text(
                            summary,
                            style: const TextStyle(fontSize: 14, height: 1.45),
                          ),
                        ),
                      ],
                    ),
                  ),
                ),
              );
            }),
          ],
        ),
      ),
    );
  }
}

class _CommentsInsightCard extends StatelessWidget {
  final Map<String, dynamic> block;
  const _CommentsInsightCard({required this.block});

  @override
  Widget build(BuildContext context) {
    final title = block['title'] as String? ?? '热评避坑与补充';
    final sentiment = (block['sentiment'] as String? ?? '').trim();
    final items = (block['items'] as List<dynamic>? ?? []).map((e) => e.toString()).toList();
    if (items.isEmpty) return const SizedBox.shrink();

    return Card(
      child: Theme(
        data: Theme.of(context).copyWith(dividerColor: Colors.transparent),
        child: ExpansionTile(
          initiallyExpanded: true,
          tilePadding: const EdgeInsets.symmetric(horizontal: 16, vertical: 2),
          childrenPadding: const EdgeInsets.fromLTRB(16, 0, 16, 14),
          leading: const Icon(Icons.forum_outlined, size: 18, color: Color(0xFFD97706)),
          title: Text(
            title,
            style: const TextStyle(fontSize: 14, fontWeight: FontWeight.w700),
          ),
          subtitle: sentiment.isNotEmpty
              ? Text(
                  sentiment,
                  style: const TextStyle(fontSize: 12, color: Color(0xFFB45309)),
                )
              : null,
          children: items
              .map(
                (comment) => Padding(
                  padding: const EdgeInsets.only(bottom: 8),
                  child: Row(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      const Text('• ', style: TextStyle(color: Color(0xFFD97706), fontWeight: FontWeight.bold)),
                      Expanded(
                        child: SelectableText(
                          comment,
                          style: const TextStyle(fontSize: 13.5, height: 1.5),
                        ),
                      ),
                    ],
                  ),
                ),
              )
              .toList(),
        ),
      ),
    );
  }
}

class _EntitiesCard extends StatelessWidget {
  final Map<String, dynamic> block;
  const _EntitiesCard({required this.block});

  @override
  Widget build(BuildContext context) {
    final title = block['title'] as String? ?? '关键信息提取';
    final items = block['items'] as List<dynamic>? ?? [];
    if (items.isEmpty) return const SizedBox.shrink();

    return Card(
      child: Padding(
        padding: const EdgeInsets.all(16),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Row(
              children: [
                const Icon(Icons.table_chart_outlined, size: 18, color: Color(0xFF7C3AED)),
                const SizedBox(width: 6),
                Text(
                  title,
                  style: const TextStyle(fontSize: 14, fontWeight: FontWeight.w700),
                ),
              ],
            ),
            const SizedBox(height: 10),
            Wrap(
              spacing: 8,
              runSpacing: 8,
              children: items.map((raw) {
                if (raw is! Map<String, dynamic>) return const SizedBox.shrink();
                final label = raw['label'] as String? ?? '';
                final value = raw['value'] as String? ?? '';
                return Container(
                  padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 7),
                  decoration: BoxDecoration(
                    color: const Color(0xFFF5F3FF),
                    borderRadius: BorderRadius.circular(10),
                    border: Border.all(color: const Color(0xFFDDD6FE)),
                  ),
                  child: RichText(
                    text: TextSpan(
                      style: const TextStyle(fontSize: 13, color: Color(0xFF1F2937)),
                      children: [
                        TextSpan(
                          text: '$label：',
                          style: const TextStyle(
                            fontWeight: FontWeight.w700,
                            color: Color(0xFF6D28D9),
                          ),
                        ),
                        TextSpan(text: value),
                      ],
                    ),
                  ),
                );
              }).toList(),
            ),
          ],
        ),
      ),
    );
  }
}

class _NoteHighlightCard extends StatelessWidget {
  final Map<String, dynamic> block;
  const _NoteHighlightCard({required this.block});

  @override
  Widget build(BuildContext context) {
    final title = block['title'] as String? ?? '原味灵感与批注';
    final content = (block['content'] as String? ?? '').trim();
    if (content.isEmpty) return const SizedBox.shrink();

    return Container(
      padding: const EdgeInsets.all(16),
      decoration: BoxDecoration(
        color: const Color(0xFFFFFBEB),
        borderRadius: BorderRadius.circular(16),
        border: Border.all(color: const Color(0xFFFDE68A)),
      ),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Row(
            children: [
              const Icon(Icons.lightbulb_outline_rounded, size: 18, color: Color(0xFFD97706)),
              const SizedBox(width: 6),
              Text(
                title,
                style: const TextStyle(
                  fontSize: 13,
                  fontWeight: FontWeight.w700,
                  color: Color(0xFF92400E),
                ),
              ),
            ],
          ),
          const SizedBox(height: 8),
          SelectableText(
            content,
            style: const TextStyle(fontSize: 14, height: 1.55, color: Color(0xFF78350F)),
          ),
        ],
      ),
    );
  }
}

class _MarkdownFallbackCard extends StatelessWidget {
  final Map<String, dynamic> block;
  const _MarkdownFallbackCard({required this.block});

  @override
  Widget build(BuildContext context) {
    final title = block['title'] as String? ?? 'AI 总结';
    final md = block['markdown'] as String? ?? '';
    return Card(
      child: Padding(
        padding: const EdgeInsets.all(16),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Text(title, style: const TextStyle(fontSize: 14, fontWeight: FontWeight.w700)),
            const SizedBox(height: 8),
            MarkdownBody(data: md, selectable: true),
          ],
        ),
      ),
    );
  }
}
