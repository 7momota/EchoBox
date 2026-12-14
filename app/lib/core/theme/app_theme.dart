import 'package:flutter/material.dart';

class SourceMeta {
  final String label;
  final IconData icon;
  final Color color;

  const SourceMeta(this.label, this.icon, this.color);
}

class AppTheme {
  static const Color primaryColor = Color(0xFF2563EB);
  static const Color surfaceBg = Color(0xFFF6F7FB);

  static ThemeData lightTheme() {
    final scheme = ColorScheme.fromSeed(
      seedColor: primaryColor,
      brightness: Brightness.light,
      surface: surfaceBg,
    );
    return ThemeData(
      useMaterial3: true,
      colorScheme: scheme,
      scaffoldBackgroundColor: surfaceBg,
      appBarTheme: const AppBarTheme(
        centerTitle: false,
        elevation: 0,
        scrolledUnderElevation: 1,
        backgroundColor: Colors.white,
        foregroundColor: Color(0xFF111827),
      ),
      cardTheme: CardTheme(
        color: Colors.white,
        elevation: 0,
        shape: RoundedRectangleBorder(
          borderRadius: BorderRadius.circular(16),
          side: const BorderSide(color: Color(0xFFE5E7EB)),
        ),
        margin: EdgeInsets.zero,
      ),
      navigationBarTheme: const NavigationBarThemeData(
        backgroundColor: Colors.white,
        elevation: 2,
      ),
    );
  }

  static SourceMeta sourceMeta(String sourceType) {
    switch (sourceType) {
      case 'heybox':
        return const SourceMeta('小黑盒', Icons.sports_esports_rounded, Color(0xFF111827));
      case 'bilibili':
        return const SourceMeta('B站', Icons.play_circle_filled_rounded, Color(0xFFFB7299));
      case 'image':
        return const SourceMeta('截图', Icons.image_rounded, Color(0xFF059669));
      case 'text':
        return const SourceMeta('文字', Icons.notes_rounded, Color(0xFF7C3AED));
      case 'web':
      default:
        return const SourceMeta('网页', Icons.public_rounded, Color(0xFF2563EB));
    }
  }

  static String statusLabel(String status) {
    switch (status) {
      case 'pending':
        return '排队中';
      case 'processing':
        return 'AI 解析中';
      case 'degraded':
        return '降级总结';
      case 'failed':
        return '解析失败';
      case 'completed':
      default:
        return '已完成';
    }
  }

  static Color statusColor(String status) {
    switch (status) {
      case 'pending':
      case 'processing':
        return const Color(0xFF2563EB);
      case 'degraded':
        return const Color(0xFFD97706);
      case 'failed':
        return const Color(0xFFDC2626);
      case 'completed':
      default:
        return const Color(0xFF059669);
    }
  }
}
