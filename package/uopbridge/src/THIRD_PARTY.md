# 第三方参考与许可

`swio.c` 的 SWIO 帧格式与收发流程参考 Charles Lohr 的
[ch32v003_swio.h](https://github.com/cnlohr/esp32s2-cookbook/blob/ca2135774b1bb2b0d8b6d600237b5950f50ecb15/ch32v003programmer/main/ch32v003_swio.h)，
针对 D1 GPIO 和时间基准重写。`ch32_flash.c` 参考 ePass U-Boot 中同为 MIT 许可的
`board/sunxi/ch32_swio.c`，复用其中的 CH32 调试模块访问和快速 Flash 擦写流程。
原文件允许 MIT/X11 或 NewBSD，采用 MIT 许可：

Copyright 2023 Charles Lohr

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.

WCH-LinkE USB 命令与应答根据实板抓包及 WCH 工具交叉核对。桥固件未包含 WCH 的
探针固件或 Flash loader。
