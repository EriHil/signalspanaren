"""FT8- och FT4-avkodare för Signalspanaren.

Protokollet (symboler, Costas-synk, Gray-kod, CRC-14, LDPC(174,91) och 77-bitarsmeddelanden) följer
WSJT-X (Franke, Taylor m.fl.) så som det är beskrivet och implementerat i ft8mon av Robert Morris
(AB1HL), i den version som följer med SDRangel (https://github.com/f4exb/sdrangel, ft8/, commit
b1013484, (C) 2023 Edouard Griffiths F4EXB). Tabellerna Nm, Mn och Gm kommer från ft8/arrays.cpp
(ursprungligen WSJT-X ldpc_174_91_c_*.f90), uppackningen från ft8/packing.cpp.
Licens: GNU GPL version 3 eller senare.

Signalbehandlingen är skriven för numpy och följer samma upplägg som WSJT-X och ft8_lib:
  1. grovsökning: spektrogram med halv symbol i tid och halv tonbredd i frekvens, Costas-poäng
  2. finsökning per kandidat: basband (frekvensdomän-decimering till 32 sampel per symbol),
     tid ±0,75 symbol och frekvens ±1 tonbredd
  3. mjuka bitar (max-log) → LDPC med belief propagation → CRC-14 → uppackning
  4. avkodade signaler subtraheras ur ljudet (GFSK-referens och utjämnad komplex amplitud),
     och sökningen körs igen så att svagare signaler under starka hittas

Avvikelser mot ft8mon/SDRangel: ingen OSD och ingen a priori-avkodning. Telemetri (0.5) packas upp
som 18 hexsiffror som i WSJT-X (SDRangel har ett fel där) och i3=4 med iflip följer WSJT-X.
"""
import logging
import math
import queue
import threading
import time

import numpy as np
from scipy.ndimage import maximum_filter
from scipy.signal import firwin, lfilter, oaconvolve
from scipy.special import erf

log = logging.getLogger("signalspanaren")

_NM = (
    (4, 31, 59, 91, 92, 96, 153), (5, 32, 60, 93, 115, 146, 0), (6, 24, 61, 94, 122, 151, 0),
    (7, 33, 62, 95, 96, 143, 0), (8, 25, 63, 83, 93, 96, 148), (6, 32, 64, 97, 126, 138, 0),
    (5, 34, 65, 78, 98, 107, 154), (9, 35, 66, 99, 139, 146, 0), (10, 36, 67, 100, 107, 126, 0),
    (11, 37, 67, 87, 101, 139, 158), (12, 38, 68, 102, 105, 155, 0), (13, 39, 69, 103, 149, 162, 0),
    (8, 40, 70, 82, 104, 114, 145), (14, 41, 71, 88, 102, 123, 156), (15, 42, 59, 106, 123, 159, 0),
    (1, 33, 72, 106, 107, 157, 0), (16, 43, 73, 108, 141, 160, 0), (17, 37, 74, 81, 109, 131, 154),
    (11, 44, 75, 110, 121, 166, 0), (45, 55, 64, 111, 130, 161, 173), (8, 46, 71, 112, 119, 166, 0),
    (18, 36, 76, 89, 113, 114, 143), (19, 38, 77, 104, 116, 163, 0), (20, 47, 70, 92, 138, 165, 0),
    (2, 48, 74, 113, 128, 160, 0), (21, 45, 78, 83, 117, 121, 151), (22, 47, 58, 118, 127, 164, 0),
    (16, 39, 62, 112, 134, 158, 0), (23, 43, 79, 120, 131, 145, 0), (19, 35, 59, 73, 110, 125, 161),
    (20, 36, 63, 94, 136, 161, 0), (14, 31, 79, 98, 132, 164, 0), (3, 44, 80, 124, 127, 169, 0),
    (19, 46, 81, 117, 135, 167, 0), (7, 49, 58, 90, 100, 105, 168), (12, 50, 61, 118, 119, 144, 0),
    (13, 51, 64, 114, 118, 157, 0), (24, 52, 76, 129, 148, 149, 0), (25, 53, 69, 90, 101, 130, 156),
    (20, 46, 65, 80, 120, 140, 170), (21, 54, 77, 100, 140, 171, 0), (35, 82, 133, 142, 171, 174, 0),
    (14, 30, 83, 113, 125, 170, 0), (4, 29, 68, 120, 134, 173, 0), (1, 4, 52, 57, 86, 136, 152),
    (26, 51, 56, 91, 122, 137, 168), (52, 84, 110, 115, 145, 168, 0), (7, 50, 81, 99, 132, 173, 0),
    (23, 55, 67, 95, 172, 174, 0), (26, 41, 77, 109, 141, 148, 0), (2, 27, 41, 61, 62, 115, 133),
    (27, 40, 56, 124, 125, 126, 0), (18, 49, 55, 124, 141, 167, 0), (6, 33, 85, 108, 116, 156, 0),
    (28, 48, 70, 85, 105, 129, 158), (9, 54, 63, 131, 147, 155, 0), (22, 53, 68, 109, 121, 174, 0),
    (3, 13, 48, 78, 95, 123, 0), (31, 69, 133, 150, 155, 169, 0), (12, 43, 66, 89, 97, 135, 159),
    (5, 39, 75, 102, 136, 167, 0), (2, 54, 86, 101, 135, 164, 0), (15, 56, 87, 108, 119, 171, 0),
    (10, 44, 82, 91, 111, 144, 149), (23, 34, 71, 94, 127, 153, 0), (11, 49, 88, 92, 142, 157, 0),
    (29, 34, 87, 97, 147, 162, 0), (30, 50, 60, 86, 137, 142, 162), (10, 53, 66, 84, 112, 128, 165),
    (22, 57, 85, 93, 140, 159, 0), (28, 32, 72, 103, 132, 166, 0), (28, 29, 84, 88, 117, 143, 150),
    (1, 26, 45, 80, 128, 147, 0), (17, 27, 89, 103, 116, 153, 0), (51, 57, 98, 163, 165, 172, 0),
    (21, 37, 73, 138, 152, 169, 0), (16, 47, 76, 130, 137, 154, 0), (3, 24, 30, 72, 104, 139, 0),
    (9, 40, 90, 106, 134, 151, 0), (15, 58, 60, 74, 111, 150, 163), (18, 42, 79, 144, 146, 152, 0),
    (25, 38, 65, 99, 122, 160, 0), (17, 42, 75, 129, 170, 172, 0),
)
_MN = (
    (16, 45, 73), (25, 51, 62), (33, 58, 78), (1, 44, 45), (2, 7, 61), (3, 6, 54), (4, 35, 48), (5, 13, 21),
    (8, 56, 79), (9, 64, 69), (10, 19, 66), (11, 36, 60), (12, 37, 58), (14, 32, 43), (15, 63, 80), (17, 28, 77),
    (18, 74, 83), (22, 53, 81), (23, 30, 34), (24, 31, 40), (26, 41, 76), (27, 57, 70), (29, 49, 65), (3, 38, 78),
    (5, 39, 82), (46, 50, 73), (51, 52, 74), (55, 71, 72), (44, 67, 72), (43, 68, 78), (1, 32, 59), (2, 6, 71),
    (4, 16, 54), (7, 65, 67), (8, 30, 42), (9, 22, 31), (10, 18, 76), (11, 23, 82), (12, 28, 61), (13, 52, 79),
    (14, 50, 51), (15, 81, 83), (17, 29, 60), (19, 33, 64), (20, 26, 73), (21, 34, 40), (24, 27, 77), (25, 55, 58),
    (35, 53, 66), (36, 48, 68), (37, 46, 75), (38, 45, 47), (39, 57, 69), (41, 56, 62), (20, 49, 53), (46, 52, 63),
    (45, 70, 75), (27, 35, 80), (1, 15, 30), (2, 68, 80), (3, 36, 51), (4, 28, 51), (5, 31, 56), (6, 20, 37),
    (7, 40, 82), (8, 60, 69), (9, 10, 49), (11, 44, 57), (12, 39, 59), (13, 24, 55), (14, 21, 65), (16, 71, 78),
    (17, 30, 76), (18, 25, 80), (19, 61, 83), (22, 38, 77), (23, 41, 50), (7, 26, 58), (29, 32, 81), (33, 40, 73),
    (18, 34, 48), (13, 42, 64), (5, 26, 43), (47, 69, 72), (54, 55, 70), (45, 62, 68), (10, 63, 67), (14, 66, 72),
    (22, 60, 74), (35, 39, 79), (1, 46, 64), (1, 24, 66), (2, 5, 70), (3, 31, 65), (4, 49, 58), (1, 4, 5),
    (6, 60, 67), (7, 32, 75), (8, 48, 82), (9, 35, 41), (10, 39, 62), (11, 14, 61), (12, 71, 74), (13, 23, 78),
    (11, 35, 55), (15, 16, 79), (7, 9, 16), (17, 54, 63), (18, 50, 57), (19, 30, 47), (20, 64, 80), (21, 28, 69),
    (22, 25, 43), (13, 22, 37), (2, 47, 51), (23, 54, 74), (26, 34, 72), (27, 36, 37), (21, 36, 63), (29, 40, 44),
    (19, 26, 57), (3, 46, 82), (14, 15, 58), (33, 52, 53), (30, 43, 52), (6, 9, 52), (27, 33, 65), (25, 69, 73),
    (38, 55, 83), (20, 39, 77), (18, 29, 56), (32, 48, 71), (42, 51, 59), (28, 44, 79), (34, 60, 62), (31, 45, 61),
    (46, 68, 77), (6, 24, 76), (8, 10, 78), (40, 41, 70), (17, 50, 53), (42, 66, 68), (4, 22, 72), (36, 64, 81),
    (13, 29, 47), (2, 8, 81), (56, 67, 73), (5, 38, 50), (12, 38, 64), (59, 72, 80), (3, 26, 79), (45, 76, 81),
    (1, 65, 74), (7, 18, 77), (11, 56, 59), (14, 39, 54), (16, 37, 66), (10, 28, 55), (15, 60, 70), (17, 25, 82),
    (20, 30, 31), (12, 67, 68), (23, 75, 80), (27, 32, 62), (24, 69, 75), (19, 21, 71), (34, 53, 61), (35, 46, 47),
    (33, 59, 76), (40, 43, 83), (41, 42, 63), (49, 75, 83), (20, 44, 48), (42, 49, 57),
)
_GM = (
    (0x83, 0x29, 0xce, 0x11, 0xbf, 0x31, 0xea, 0xf5, 0x09, 0xf2, 0x7f, 0xc0),
    (0x76, 0x1c, 0x26, 0x4e, 0x25, 0xc2, 0x59, 0x33, 0x54, 0x93, 0x13, 0x20),
    (0xdc, 0x26, 0x59, 0x02, 0xfb, 0x27, 0x7c, 0x64, 0x10, 0xa1, 0xbd, 0xc0),
    (0x1b, 0x3f, 0x41, 0x78, 0x58, 0xcd, 0x2d, 0xd3, 0x3e, 0xc7, 0xf6, 0x20),
    (0x09, 0xfd, 0xa4, 0xfe, 0xe0, 0x41, 0x95, 0xfd, 0x03, 0x47, 0x83, 0xa0),
    (0x07, 0x7c, 0xcc, 0xc1, 0x1b, 0x88, 0x73, 0xed, 0x5c, 0x3d, 0x48, 0xa0),
    (0x29, 0xb6, 0x2a, 0xfe, 0x3c, 0xa0, 0x36, 0xf4, 0xfe, 0x1a, 0x9d, 0xa0),
    (0x60, 0x54, 0xfa, 0xf5, 0xf3, 0x5d, 0x96, 0xd3, 0xb0, 0xc8, 0xc3, 0xe0),
    (0xe2, 0x07, 0x98, 0xe4, 0x31, 0x0e, 0xed, 0x27, 0x88, 0x4a, 0xe9, 0x00),
    (0x77, 0x5c, 0x9c, 0x08, 0xe8, 0x0e, 0x26, 0xdd, 0xae, 0x56, 0x31, 0x80),
    (0xb0, 0xb8, 0x11, 0x02, 0x8c, 0x2b, 0xf9, 0x97, 0x21, 0x34, 0x87, 0xc0),
    (0x18, 0xa0, 0xc9, 0x23, 0x1f, 0xc6, 0x0a, 0xdf, 0x5c, 0x5e, 0xa3, 0x20),
    (0x76, 0x47, 0x1e, 0x83, 0x02, 0xa0, 0x72, 0x1e, 0x01, 0xb1, 0x2b, 0x80),
    (0xff, 0xbc, 0xcb, 0x80, 0xca, 0x83, 0x41, 0xfa, 0xfb, 0x47, 0xb2, 0xe0),
    (0x66, 0xa7, 0x2a, 0x15, 0x8f, 0x93, 0x25, 0xa2, 0xbf, 0x67, 0x17, 0x00),
    (0xc4, 0x24, 0x36, 0x89, 0xfe, 0x85, 0xb1, 0xc5, 0x13, 0x63, 0xa1, 0x80),
    (0x0d, 0xff, 0x73, 0x94, 0x14, 0xd1, 0xa1, 0xb3, 0x4b, 0x1c, 0x27, 0x00),
    (0x15, 0xb4, 0x88, 0x30, 0x63, 0x6c, 0x8b, 0x99, 0x89, 0x49, 0x72, 0xe0),
    (0x29, 0xa8, 0x9c, 0x0d, 0x3d, 0xe8, 0x1d, 0x66, 0x54, 0x89, 0xb0, 0xe0),
    (0x4f, 0x12, 0x6f, 0x37, 0xfa, 0x51, 0xcb, 0xe6, 0x1b, 0xd6, 0xb9, 0x40),
    (0x99, 0xc4, 0x72, 0x39, 0xd0, 0xd9, 0x7d, 0x3c, 0x84, 0xe0, 0x94, 0x00),
    (0x19, 0x19, 0xb7, 0x51, 0x19, 0x76, 0x56, 0x21, 0xbb, 0x4f, 0x1e, 0x80),
    (0x09, 0xdb, 0x12, 0xd7, 0x31, 0xfa, 0xee, 0x0b, 0x86, 0xdf, 0x6b, 0x80),
    (0x48, 0x8f, 0xc3, 0x3d, 0xf4, 0x3f, 0xbd, 0xee, 0xa4, 0xea, 0xfb, 0x40),
    (0x82, 0x74, 0x23, 0xee, 0x40, 0xb6, 0x75, 0xf7, 0x56, 0xeb, 0x5f, 0xe0),
    (0xab, 0xe1, 0x97, 0xc4, 0x84, 0xcb, 0x74, 0x75, 0x71, 0x44, 0xa9, 0xa0),
    (0x2b, 0x50, 0x0e, 0x4b, 0xc0, 0xec, 0x5a, 0x6d, 0x2b, 0xdb, 0xdd, 0x00),
    (0xc4, 0x74, 0xaa, 0x53, 0xd7, 0x02, 0x18, 0x76, 0x16, 0x69, 0x36, 0x00),
    (0x8e, 0xba, 0x1a, 0x13, 0xdb, 0x33, 0x90, 0xbd, 0x67, 0x18, 0xce, 0xc0),
    (0x75, 0x38, 0x44, 0x67, 0x3a, 0x27, 0x78, 0x2c, 0xc4, 0x20, 0x12, 0xe0),
    (0x06, 0xff, 0x83, 0xa1, 0x45, 0xc3, 0x70, 0x35, 0xa5, 0xc1, 0x26, 0x80),
    (0x3b, 0x37, 0x41, 0x78, 0x58, 0xcc, 0x2d, 0xd3, 0x3e, 0xc3, 0xf6, 0x20),
    (0x9a, 0x4a, 0x5a, 0x28, 0xee, 0x17, 0xca, 0x9c, 0x32, 0x48, 0x42, 0xc0),
    (0xbc, 0x29, 0xf4, 0x65, 0x30, 0x9c, 0x97, 0x7e, 0x89, 0x61, 0x0a, 0x40),
    (0x26, 0x63, 0xae, 0x6d, 0xdf, 0x8b, 0x5c, 0xe2, 0xbb, 0x29, 0x48, 0x80),
    (0x46, 0xf2, 0x31, 0xef, 0xe4, 0x57, 0x03, 0x4c, 0x18, 0x14, 0x41, 0x80),
    (0x3f, 0xb2, 0xce, 0x85, 0xab, 0xe9, 0xb0, 0xc7, 0x2e, 0x06, 0xfb, 0xe0),
    (0xde, 0x87, 0x48, 0x1f, 0x28, 0x2c, 0x15, 0x39, 0x71, 0xa0, 0xa2, 0xe0),
    (0xfc, 0xd7, 0xcc, 0xf2, 0x3c, 0x69, 0xfa, 0x99, 0xbb, 0xa1, 0x41, 0x20),
    (0xf0, 0x26, 0x14, 0x47, 0xe9, 0x49, 0x0c, 0xa8, 0xe4, 0x74, 0xce, 0xc0),
    (0x44, 0x10, 0x11, 0x58, 0x18, 0x19, 0x6f, 0x95, 0xcd, 0xd7, 0x01, 0x20),
    (0x08, 0x8f, 0xc3, 0x1d, 0xf4, 0xbf, 0xbd, 0xe2, 0xa4, 0xea, 0xfb, 0x40),
    (0xb8, 0xfe, 0xf1, 0xb6, 0x30, 0x77, 0x29, 0xfb, 0x0a, 0x07, 0x8c, 0x00),
    (0x5a, 0xfe, 0xa7, 0xac, 0xcc, 0xb7, 0x7b, 0xbc, 0x9d, 0x99, 0xa9, 0x00),
    (0x49, 0xa7, 0x01, 0x6a, 0xc6, 0x53, 0xf6, 0x5e, 0xcd, 0xc9, 0x07, 0x60),
    (0x19, 0x44, 0xd0, 0x85, 0xbe, 0x4e, 0x7d, 0xa8, 0xd6, 0xcc, 0x7d, 0x00),
    (0x25, 0x1f, 0x62, 0xad, 0xc4, 0x03, 0x2f, 0x0e, 0xe7, 0x14, 0x00, 0x20),
    (0x56, 0x47, 0x1f, 0x87, 0x02, 0xa0, 0x72, 0x1e, 0x00, 0xb1, 0x2b, 0x80),
    (0x2b, 0x8e, 0x49, 0x23, 0xf2, 0xdd, 0x51, 0xe2, 0xd5, 0x37, 0xfa, 0x00),
    (0x6b, 0x55, 0x0a, 0x40, 0xa6, 0x6f, 0x47, 0x55, 0xde, 0x95, 0xc2, 0x60),
    (0xa1, 0x8a, 0xd2, 0x8d, 0x4e, 0x27, 0xfe, 0x92, 0xa4, 0xf6, 0xc8, 0x40),
    (0x10, 0xc2, 0xe5, 0x86, 0x38, 0x8c, 0xb8, 0x2a, 0x3d, 0x80, 0x75, 0x80),
    (0xef, 0x34, 0xa4, 0x18, 0x17, 0xee, 0x02, 0x13, 0x3d, 0xb2, 0xeb, 0x00),
    (0x7e, 0x9c, 0x0c, 0x54, 0x32, 0x5a, 0x9c, 0x15, 0x83, 0x6e, 0x00, 0x00),
    (0x36, 0x93, 0xe5, 0x72, 0xd1, 0xfd, 0xe4, 0xcd, 0xf0, 0x79, 0xe8, 0x60),
    (0xbf, 0xb2, 0xce, 0xc5, 0xab, 0xe1, 0xb0, 0xc7, 0x2e, 0x07, 0xfb, 0xe0),
    (0x7e, 0xe1, 0x82, 0x30, 0xc5, 0x83, 0xcc, 0xcc, 0x57, 0xd4, 0xb0, 0x80),
    (0xa0, 0x66, 0xcb, 0x2f, 0xed, 0xaf, 0xc9, 0xf5, 0x26, 0x64, 0x12, 0x60),
    (0xbb, 0x23, 0x72, 0x5a, 0xbc, 0x47, 0xcc, 0x5f, 0x4c, 0xc4, 0xcd, 0x20),
    (0xde, 0xd9, 0xdb, 0xa3, 0xbe, 0xe4, 0x0c, 0x59, 0xb5, 0x60, 0x9b, 0x40),
    (0xd9, 0xa7, 0x01, 0x6a, 0xc6, 0x53, 0xe6, 0xde, 0xcd, 0xc9, 0x03, 0x60),
    (0x9a, 0xd4, 0x6a, 0xed, 0x5f, 0x70, 0x7f, 0x28, 0x0a, 0xb5, 0xfc, 0x40),
    (0xe5, 0x92, 0x1c, 0x77, 0x82, 0x25, 0x87, 0x31, 0x6d, 0x7d, 0x3c, 0x20),
    (0x4f, 0x14, 0xda, 0x82, 0x42, 0xa8, 0xb8, 0x6d, 0xca, 0x73, 0x35, 0x20),
    (0x8b, 0x8b, 0x50, 0x7a, 0xd4, 0x67, 0xd4, 0x44, 0x1d, 0xf7, 0x70, 0xe0),
    (0x22, 0x83, 0x1c, 0x9c, 0xf1, 0x16, 0x94, 0x67, 0xad, 0x04, 0xb6, 0x80),
    (0x21, 0x3b, 0x83, 0x8f, 0xe2, 0xae, 0x54, 0xc3, 0x8e, 0xe7, 0x18, 0x00),
    (0x5d, 0x92, 0x6b, 0x6d, 0xd7, 0x1f, 0x08, 0x51, 0x81, 0xa4, 0xe1, 0x20),
    (0x66, 0xab, 0x79, 0xd4, 0xb2, 0x9e, 0xe6, 0xe6, 0x95, 0x09, 0xe5, 0x60),
    (0x95, 0x81, 0x48, 0x68, 0x2d, 0x74, 0x8a, 0x38, 0xdd, 0x68, 0xba, 0xa0),
    (0xb8, 0xce, 0x02, 0x0c, 0xf0, 0x69, 0xc3, 0x2a, 0x72, 0x3a, 0xb1, 0x40),
    (0xf4, 0x33, 0x1d, 0x6d, 0x46, 0x16, 0x07, 0xe9, 0x57, 0x52, 0x74, 0x60),
    (0x6d, 0xa2, 0x3b, 0xa4, 0x24, 0xb9, 0x59, 0x61, 0x33, 0xcf, 0x9c, 0x80),
    (0xa6, 0x36, 0xbc, 0xbc, 0x7b, 0x30, 0xc5, 0xfb, 0xea, 0xe6, 0x7f, 0xe0),
    (0x5c, 0xb0, 0xd8, 0x6a, 0x07, 0xdf, 0x65, 0x4a, 0x90, 0x89, 0xa2, 0x00),
    (0xf1, 0x1f, 0x10, 0x68, 0x48, 0x78, 0x0f, 0xc9, 0xec, 0xdd, 0x80, 0xa0),
    (0x1f, 0xbb, 0x53, 0x64, 0xfb, 0x8d, 0x2c, 0x9d, 0x73, 0x0d, 0x5b, 0xa0),
    (0xfc, 0xb8, 0x6b, 0xc7, 0x0a, 0x50, 0xc9, 0xd0, 0x2a, 0x5d, 0x03, 0x40),
    (0xa5, 0x34, 0x43, 0x30, 0x29, 0xea, 0xc1, 0x5f, 0x32, 0x2e, 0x34, 0xc0),
    (0xc9, 0x89, 0xd9, 0xc7, 0xc3, 0xd3, 0xb8, 0xc5, 0x5d, 0x75, 0x13, 0x00),
    (0x7b, 0xb3, 0x8b, 0x2f, 0x01, 0x86, 0xd4, 0x66, 0x43, 0xae, 0x96, 0x20),
    (0x26, 0x44, 0xeb, 0xad, 0xeb, 0x44, 0xb9, 0x46, 0x7d, 0x1f, 0x42, 0xc0),
    (0x60, 0x8c, 0xc8, 0x57, 0x59, 0x4b, 0xfb, 0xb5, 0x5d, 0x69, 0x60, 0x00),
)

# ════════════════════════════════════════════════════════════════════
# Lägen
# ════════════════════════════════════════════════════════════════════
FS = 12000                                    # avkodarens ljudtakt


class Lage:
    def __init__(self, namn, sps, nsym, ntone, sync_pos, costas, gray, bits, period, bt, fonster):
        self.namn = namn
        self.sps = sps                        # sampel per symbol vid 12 kHz
        self.nsym = nsym
        self.ntone = ntone
        self.spacing = FS / sps               # tonavstånd (Hz) = symboltakt
        self.sync_pos = sync_pos
        self.costas = costas
        self.gray = gray
        self.bits = bits
        self.period = period                  # periodlängd (s)
        self.bt = bt                          # GFSK-parameter
        self.fonster = fonster                # (före periodstart, efter periodstart) i s som avkodas
        self.dec = sps // 32                  # decimering till 32 sampel per symbol
        self.sync_sym = np.array([p + i for p in sync_pos for i in range(len(costas[0]))])
        self.sync_ton = np.array([c for blk in costas for c in blk])
        alla = np.arange(nsym)
        self.data_sym = alla[~np.isin(alla, self.sync_sym)]
        assert len(self.data_sym) * bits == 174


FT8 = Lage("FT8", 1920, 79, 8, (0, 36, 72), [(3, 1, 4, 0, 6, 5, 2)] * 3, (0, 1, 3, 2, 5, 6, 4, 7), 3,
           15.0, 2.0, (1.0, 15.8))
FT4 = Lage("FT4", 576, 103, 4, (0, 33, 66, 99), [(0, 1, 3, 2), (1, 0, 2, 3), (2, 3, 1, 0), (3, 2, 0, 1)],
           (0, 1, 3, 2), 2, 7.5, 1.0, (1.0, 8.0))
LAGEN = {"FT8": FT8, "FT4": FT4}

FT4_RVEC = np.array([0, 1, 0, 0, 1, 0, 1, 0, 0, 1, 0, 1, 1, 1, 1, 0, 1, 0, 0, 0, 1, 0, 0, 1, 1, 0, 1, 1, 0,
                     1, 0, 0, 1, 0, 1, 1, 0, 0, 0, 0, 1, 0, 0, 0, 1, 0, 1, 0, 0, 1, 1, 1, 1, 0, 0, 1, 0, 1,
                     0, 1, 0, 1, 0, 1, 1, 0, 1, 1, 1, 1, 1, 0, 0, 0, 1, 0, 1], np.uint8)

# Vanliga uppringningsfrekvenser (MHz). FT4 väljs automatiskt nära dessa, annars FT8.
FT8_DIAL = (0.136, 0.474, 1.840, 3.573, 5.357, 7.074, 10.136, 14.074, 18.100, 21.074, 24.915, 28.074, 50.313,
            50.323, 70.154, 144.174)
FT4_DIAL = (3.575, 7.0475, 10.140, 14.080, 18.104, 21.140, 24.919, 28.180, 50.318, 144.170)


def valj_lage(dial_hz):
    """FT4 inom ±3 kHz från en FT4-frekvens, annars FT8."""
    mhz = dial_hz / 1e6
    return FT4 if any(abs(mhz - f) < 0.003 for f in FT4_DIAL) else FT8


# ════════════════════════════════════════════════════════════════════
# CRC-14 och LDPC(174,91)
# ════════════════════════════════════════════════════════════════════
_DIV = np.array([1, 1, 0, 0, 1, 1, 1, 0, 1, 0, 1, 0, 1, 1, 1], np.uint8)     # 0x2757 med ledande etta


def crc14(bits):
    """CRC-14 (0x2757) över bitarna, som i ft8mon LDPC::ft8_crc."""
    m = np.concatenate((np.asarray(bits, np.uint8), np.zeros(14, np.uint8)))
    for i in range(len(bits)):
        if m[i]:
            m[i:i + 15] ^= _DIV
    return m[-14:]


def crc_ok(a91):
    """a91 = 77 meddelandebitar + 14 CRC-bitar. CRC räknas över 77 bitar + 5 nollor (82)."""
    a91 = np.asarray(a91, np.uint8)
    if not a91[:77].any():
        return False
    return np.array_equal(crc14(np.concatenate((a91[:77], np.zeros(5, np.uint8)))), a91[77:91])


_NMv = np.array(_NM, np.int64) - 1                     # (83, 7), −1 = tom
_MNv = np.array(_MN, np.int64) - 1                     # (174, 3)
_NM_OK = _NMv >= 0
_NM_IDX = np.where(_NM_OK, _NMv, 0)
# plats j i variabelns lista där kontroll m finns, och plats i i kontrollens lista där variabel n finns
_NM_SLOT = np.zeros_like(_NMv)
for _m in range(83):
    for _i in range(7):
        _n = _NMv[_m, _i]
        if _n >= 0:
            _NM_SLOT[_m, _i] = int(np.nonzero(_MNv[_n] == _m)[0][0])
_MN_POS = np.zeros_like(_MNv)
for _n in range(174):
    for _j in range(3):
        _MN_POS[_n, _j] = int(np.nonzero(_NMv[_MNv[_n, _j]] == _n)[0][0])
_GBIT = np.array([[(_GM[i][j // 8] >> (7 - j % 8)) & 1 for j in range(91)] for i in range(83)], np.uint8)


def ldpc_koda(a91):
    """91 bitar → 174 bitar (systematisk kod: a91 följt av 83 paritetsbitar)."""
    a91 = np.asarray(a91, np.uint8)
    return np.concatenate((a91, (_GBIT @ a91) % 2)).astype(np.uint8)


def paritetsfel(bits):
    """Antal kontroller som inte stämmer."""
    x = np.where(_NM_OK, bits[_NM_IDX], 0).sum(axis=1) % 2
    return int(x.sum())


def ldpc_avkoda(llr, iters=30):
    """Belief propagation i log-domän (som ft8_lib bp_decode). llr > 0 betyder bit 1.
    Returnerar (174 bitar, antal paritetsfel)."""
    llr = np.asarray(llr, np.float64)
    tov = np.zeros((174, 3))
    bast, bast_fel = None, 999
    for _ in range(iters):
        zn = llr + tov.sum(axis=1)
        plain = (zn > 0).astype(np.uint8)
        fel = paritetsfel(plain)
        if fel < bast_fel:
            bast, bast_fel = plain, fel
        if fel == 0:
            break
        Tnm = zn[_NM_IDX] - tov[_NM_IDX, _NM_SLOT]
        toc = np.where(_NM_OK, np.tanh(-0.5 * Tnm), 1.0)
        # produkt av alla utom den egna (prefix·suffix)
        pre = np.cumprod(np.hstack((np.ones((83, 1)), toc[:, :-1])), axis=1)
        suf = np.cumprod(np.hstack((np.ones((83, 1)), toc[:, :0:-1])), axis=1)[:, ::-1]
        Tmn = np.clip(pre * suf, -0.999999, 0.999999)
        tov = -2.0 * np.arctanh(Tmn[_MNv, _MN_POS])
    return bast, bast_fel


# ════════════════════════════════════════════════════════════════════
# 77-bitarsmeddelanden (packing.cpp / WSJT-X packjt77)
# ════════════════════════════════════════════════════════════════════
NTOKENS = 2063592
MAX22 = 4194304
NGBASE = 180 * 180
_C1 = " 0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
_C2 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
_C3 = "0123456789"
_C4 = " ABCDEFGHIJKLMNOPQRSTUVWXYZ"
_C38 = " 0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ/"
_C42 = " 0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ+-./?"
RU_STATES = ("AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "FL", "GA", "HI", "ID", "IL", "IN", "IA", "KS",
             "KY", "LA", "ME", "MD", "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH", "NJ", "NM", "NY",
             "NC", "ND", "OH", "OK", "OR", "PA", "RI", "SC", "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV",
             "WI", "WY", "NB", "NS", "QC", "ON", "MB", "SK", "AB", "BC", "NWT", "NF", "LB", "NU", "YT", "PEI",
             "DC")
SECTIONS = ("AB", "AK", "AL", "AR", "AZ", "BC", "CO", "CT", "DE", "EB", "EMA", "ENY", "EPA", "EWA", "GA",
            "GTA", "IA", "ID", "IL", "IN", "KS", "KY", "LA", "LAX", "MAR", "MB", "MDC", "ME", "MI", "MN",
            "MO", "MS", "MT", "NC", "ND", "NE", "NFL", "NH", "NL", "NLI", "NM", "NNJ", "NNY", "NT", "NTX",
            "NV", "OH", "OK", "ONE", "ONN", "ONS", "OR", "ORG", "PAC", "PR", "QC", "RI", "SB", "SC", "SCV",
            "SD", "SDG", "SF", "SFL", "SJV", "SK", "SNJ", "STX", "SV", "TN", "UT", "VA", "VI", "VT", "WCF",
            "WI", "WMA", "WNY", "WPA", "WTX", "WV", "WWA", "WY", "DX")


def _un(a, start, n):
    x = 0
    for b in a[start:start + n]:
        x = (x << 1) | int(b)
    return x


def _pa(a, start, n, x):
    for i in range(n):
        a[start + n - 1 - i] = (x >> i) & 1


def ihashcall(call, m):
    call = call.strip()[:11].ljust(11)
    x = 0
    for c in call:
        j = _C38.find(c)
        x = 38 * x + (j if j >= 0 else 0)
    x = (x * 47055833459) & 0xFFFFFFFFFFFFFFFF
    return x >> (64 - m)


class Hashar:
    """Anropssignaler som setts, så att hashade signaler (<...>) kan visas med namn."""

    def __init__(self):
        self.h22, self.h12, self.h10 = {}, {}, {}
        self.lock = threading.Lock()

    def kom_ihag(self, call):
        call = call.strip()
        if len(call) >= 3 and not call.startswith("<") and " " not in call:
            with self.lock:
                self.h22[ihashcall(call, 22)] = call
                self.h12[ihashcall(call, 12)] = call
                self.h10[ihashcall(call, 10)] = call

    def sla(self, tab, x, bitar):
        with self.lock:
            c = getattr(self, tab).get(x)
        return f"<{c}>" if c else "<...>"


def unpackcall(x, hashar):
    if x == 0:
        return "DE"
    if x == 1:
        return "QRZ"
    if x == 2:
        return "CQ"
    if x <= 1002:
        return f"CQ {x - 3:03d}"
    if x <= 532443:
        x -= 1003
        s = ""
        for d in (27 ** 3, 27 ** 2, 27, 1):
            s += _C4[x // d]
            x %= d
        return "CQ " + s.strip()
    if x < NTOKENS:
        return "<TOKEN>"
    x -= NTOKENS
    if x < MAX22:
        return hashar.sla("h22", x, 22)
    x -= MAX22
    a = [""] * 6
    a[5] = _C4[x % 27]; x //= 27
    a[4] = _C4[x % 27]; x //= 27
    a[3] = _C4[x % 27]; x //= 27
    a[2] = _C3[x % 10]; x //= 10
    a[1] = _C2[x % 36]; x //= 36
    a[0] = _C1[x] if x < len(_C1) else "?"
    return "".join(a).strip()


def unpackgrid15(ng, ir):
    if ng < NGBASE:
        x1, ng = divmod(ng, 1800)
        x2, ng = divmod(ng, 100)
        x3, x4 = divmod(ng, 10)
        return chr(65 + x1) + chr(65 + x2) + str(x3) + str(x4)
    ng -= NGBASE
    if ng == 1:
        return ""
    if ng == 2:
        return "RRR"
    if ng == 3:
        return "RR73"
    if ng == 4:
        return "73"
    db = ng - 35
    return f"{'R' if ir else ''}{'+' if db >= 0 else '-'}{abs(db):02d}"


def unpackgrid25(ng):
    out = ""
    for d, alfa in ((18 * 10 * 10 * 25 * 25, "A"), (10 * 10 * 25 * 25, "A"), (10 * 25 * 25, "0"),
                    (25 * 25, "0"), (25, "A"), (1, "A")):
        v, ng = divmod(ng, d)
        out += chr(ord(alfa) + v)
    return out


def unpack(a77, hashar):
    """77 bitar → (text, avsändare, mottagare/CQ, lokator eller rapport, typ "i3[.n3]")."""
    i3 = _un(a77, 74, 3)
    n3 = _un(a77, 71, 3)
    typ = f"{i3}.{n3}" if i3 == 0 else str(i3)
    if i3 == 0 and n3 == 0:                                   # fritext, 13 tecken
        x = _un(a77, 0, 71)
        s = ""
        for _ in range(13):
            x, r = divmod(x, 42)
            s = _C42[r] + s
        return s.strip(), "", "", "", typ
    if i3 == 0 and n3 == 1:                                   # DXpedition
        c1 = unpackcall(_un(a77, 0, 28), hashar)
        c2 = unpackcall(_un(a77, 28, 28), hashar)
        h = hashar.sla("h10", _un(a77, 56, 10), 10)
        r = 2 * _un(a77, 66, 5) - 30
        rap = f"{'+' if r >= 0 else '-'}{abs(r):02d}"
        return f"{c1} RR73; {c2} {h} {rap}", h, f"{c1};{c2}", rap, typ
    if i3 == 0 and n3 in (3, 4):                              # ARRL Field Day
        c1 = unpackcall(_un(a77, 0, 28), hashar)
        c2 = unpackcall(_un(a77, 28, 28), hashar)
        R = a77[56]
        ntx = _un(a77, 57, 4) + (16 if n3 == 4 else 0)
        klass = _un(a77, 61, 3)
        sek = _un(a77, 64, 7)
        sektion = SECTIONS[sek - 1] if 1 <= sek <= len(SECTIONS) else ""
        hashar.kom_ihag(c1); hashar.kom_ihag(c2)
        return f"{c1} {c2} {'R ' if R else ''}{ntx + 1}{chr(65 + klass)} {sektion}".strip(), c2, c1, "", typ
    if i3 == 0 and n3 == 5:                                   # telemetri, 71 bitar = 18 hexsiffror
        return f"{_un(a77, 0, 71):018X}", "", "", "", typ
    if i3 in (1, 2):                                          # vanligt meddelande (2 = EU VHF /P)
        c1 = unpackcall(_un(a77, 0, 28), hashar)
        r1 = a77[28]
        c2 = unpackcall(_un(a77, 29, 28), hashar)
        r2 = a77[57]
        ir = a77[58]
        loc = unpackgrid15(_un(a77, 59, 15), ir)
        hashar.kom_ihag(c1); hashar.kom_ihag(c2)
        pr = "/R" if i3 == 1 else "/P"
        t1 = c1 + (pr if r1 else "")
        t2 = c2 + (pr if r2 else "")
        return f"{t1} {t2} {loc}".strip(), t2, t1, loc, typ
    if i3 == 3:                                               # ARRL RTTY Roundup
        tu = a77[0]
        c1 = unpackcall(_un(a77, 1, 28), hashar)
        c2 = unpackcall(_un(a77, 29, 28), hashar)
        r = a77[57]
        rst = 529 + 10 * _un(a77, 58, 3)
        ser = _un(a77, 61, 13)
        sertxt = RU_STATES[ser - 8001] if 8000 < ser <= 8000 + len(RU_STATES) else f"{ser:04d}"
        hashar.kom_ihag(c1); hashar.kom_ihag(c2)
        return f"{'TU; ' if tu else ''}{c1} {c2} {'R ' if r else ''}{rst} {sertxt}", c2, c1, "", typ
    if i3 == 4:                                               # anropssignal som inte ryms i 28 bitar
        n58 = _un(a77, 12, 58)
        s = ""
        for _ in range(11):
            n58, r = divmod(n58, 38)
            s = _C38[r] + s
        call = s.strip()
        hashar.kom_ihag(call)
        if a77[73]:
            return f"CQ {call}", call, "CQ", "", typ
        h = hashar.sla("h12", _un(a77, 0, 12), 12)
        c1, c2 = (call, h) if a77[70] else (h, call)
        suf = {1: "RRR", 2: "RR73", 3: "73"}.get(_un(a77, 71, 2), "")
        return f"{c1} {c2} {suf}".strip(), c2, c1, suf, typ
    if i3 == 5:                                               # EU VHF med 6-teckens lokator
        c1 = hashar.sla("h12", _un(a77, 0, 12), 12)
        c2 = hashar.sla("h22", _un(a77, 12, 22), 22)
        r = a77[34]
        rst = 52 + 10 * _un(a77, 35, 3)
        nr = _un(a77, 38, 11)
        loc = unpackgrid25(_un(a77, 49, 25))
        return f"{c1} {c2} {'R ' if r else ''}{rst}{nr:04d} {loc}", c2, c1, loc, typ
    return f"okänd typ i3={i3} n3={n3}", "", "", "", typ


def packcall(call):
    """Standardanropssignal / CQ / QRZ / DE → c28 (för tester och självtest)."""
    if call == "DE":
        return 0
    if call == "QRZ":
        return 1
    if call == "CQ":
        return 2
    if call.startswith("CQ "):
        arg = call[3:]
        if arg.isdigit() and len(arg) == 3:
            return 3 + int(arg)
        x = 0
        for ch in arg.rjust(4):
            x = 27 * x + _C4.index(ch)
        return 1003 + x
    import re
    m = re.fullmatch(r"([A-Z0-9]?[A-Z0-9])(\d)([A-Z]{1,3})", call)
    if not m or (len(m.group(1)) == 1 and m.group(1).isdigit()):
        raise ValueError(f"inte en standardsignal: {call}")
    pre, num, suf = m.groups()
    pre = pre.rjust(2)
    i1 = _C1.index(pre[0])
    i2 = _C2.index(pre[1])
    s = suf.ljust(3)
    return (NTOKENS + MAX22 + 36 * 10 * 27 ** 3 * i1 + 10 * 27 ** 3 * i2 + 27 ** 3 * int(num)
            + 27 * 27 * _C4.index(s[0]) + 27 * _C4.index(s[1]) + _C4.index(s[2]))


def packgrid(loc):
    if loc == "":
        return NGBASE + 1
    if loc in ("RRR", "RR73", "73"):
        return NGBASE + {"RRR": 2, "RR73": 3, "73": 4}[loc]
    if len(loc) == 4 and loc[:2].isalpha() and loc[2:].isdigit():
        return (ord(loc[0]) - 65) * 1800 + (ord(loc[1]) - 65) * 100 + int(loc[2]) * 10 + int(loc[3])
    s = -1 if loc[0] == "-" else 1
    return NGBASE + 35 + s * int(loc[1:])


def pack_std(c1, c2, loc):
    """Meddelande av typ 1, t.ex. ("CQ", "SM5ABC", "JO89") → 77 bitar."""
    a = np.zeros(77, np.uint8)
    r = loc.startswith("R") and loc not in ("RRR", "RR73")
    _pa(a, 0, 28, packcall(c1))
    _pa(a, 29, 28, packcall(c2))
    a[58] = 1 if r else 0
    _pa(a, 59, 15, packgrid(loc[1:] if r else loc))
    _pa(a, 74, 3, 1)
    return a


def pack_fritext(text):
    a = np.zeros(77, np.uint8)
    s = text.upper()[:13].ljust(13)
    x = 0
    for ch in s:
        j = _C42.find(ch)
        x = 42 * x + (j if j >= 0 else 0)
    _pa(a, 0, 71, x)
    return a


def lokator_till_pos(loc):
    """Fyrteckens Maidenhead-lokator → (lat, lon) i rutans mitt, annars None."""
    if len(loc) < 4 or not ("A" <= loc[0] <= "R" and "A" <= loc[1] <= "R" and loc[2:4].isdigit()):
        return None
    lon = (ord(loc[0]) - 65) * 20 - 180 + int(loc[2]) * 2 + 1.0
    lat = (ord(loc[1]) - 65) * 10 - 90 + int(loc[3]) + 0.5
    return (lat, lon)


# ════════════════════════════════════════════════════════════════════
# Kodning till toner och GFSK-vågform (för subtraktion och tester)
# ════════════════════════════════════════════════════════════════════
def koda_toner(a77, lage):
    """77 meddelandebitar → tonnummer för alla symboler."""
    a77 = np.asarray(a77, np.uint8)
    if lage is FT4:
        a77 = a77 ^ FT4_RVEC
    a91 = np.concatenate((a77, crc14(np.concatenate((a77, np.zeros(5, np.uint8))))))
    return toner_fran_kod(ldpc_koda(a91), lage)


def toner_fran_kod(a174, lage):
    ton = np.zeros(lage.nsym, np.int64)
    ton[lage.sync_sym] = lage.sync_ton
    b = np.asarray(a174, np.int64).reshape(-1, lage.bits)
    v = np.zeros(len(b), np.int64)
    for k in range(lage.bits):
        v = (v << 1) | b[:, k]
    ton[lage.data_sym] = np.array(lage.gray)[v]
    return ton


def _gfsk_puls(bt, sps):
    k = math.pi * math.sqrt(2.0 / math.log(2.0))
    t = (np.arange(3 * sps) - 1.5 * sps) / sps
    return 0.5 * (erf(k * bt * (t + 0.5)) - erf(k * bt * (t - 0.5)))


_PULS = {}


def gfsk_fas(toner, lage, f0, fs=FS):
    """Fasen (radianer) för en GFSK-signal med ton 0 på f0 Hz, som WSJT-X gen_ft8wave/gen_ft4wave."""
    sps = lage.sps
    if lage.namn not in _PULS:
        _PULS[lage.namn] = _gfsk_puls(lage.bt, sps)
    p = _PULS[lage.namn]
    n = len(toner)
    dphi_peak = 2 * math.pi / sps
    dphi = np.zeros((n + 2) * sps)
    for j, t in enumerate(toner):
        dphi[j * sps:(j + 3) * sps] += dphi_peak * p * t
    dphi[0:2 * sps] += dphi_peak * toner[0] * p[sps:3 * sps]
    dphi[n * sps:(n + 2) * sps] += dphi_peak * toner[-1] * p[0:2 * sps]
    dphi = dphi[sps:(n + 1) * sps] + 2 * math.pi * f0 / fs
    return np.concatenate(([0.0], np.cumsum(dphi)[:-1]))


def syntes(a77, lage, f0, fs=FS):
    """Reell ljudsignal (amplitud 1) för ett meddelande, med mjuk start och slut som WSJT-X."""
    x = np.sin(gfsk_fas(koda_toner(a77, lage), lage, f0, fs))
    nr = lage.sps // 8
    ramp = 0.5 * (1 - np.cos(np.pi * np.arange(nr) / nr))
    x[:nr] *= ramp
    x[-nr:] *= ramp[::-1]
    return x


# ════════════════════════════════════════════════════════════════════
# Avkodning av ett ljudfönster
# ════════════════════════════════════════════════════════════════════
class Resultat(dict):
    pass


def _grovsok(x, lage, fmin, fmax, max_kand, tmax_frames):
    """Spektrogram (halv symbol i tid, halv ton i frekvens) och Costas-poäng → kandidater (t, bin, poäng)."""
    sps, hop = lage.sps, lage.sps // 2
    nfft = 2 * sps
    if len(x) < sps:
        return []
    fr = np.lib.stride_tricks.sliding_window_view(x, sps)[::hop]
    P = np.fft.rfft(fr, n=nfft, axis=1)
    P = 10 * np.log10(P.real ** 2 + P.imag ** 2 + 1e-12)
    T = P.shape[0]
    span = 2 * (lage.nsym - 1)
    Tc = min(T - span, tmax_frames)
    if Tc <= 0:
        return []
    b0 = int(fmin / (lage.spacing / 2))
    b1 = min(int(fmax / (lage.spacing / 2)) - 2 * (lage.ntone - 1), P.shape[1] - 2 * lage.ntone)
    if b1 <= b0:
        return []
    nb = b1 - b0
    acc = np.zeros((Tc, nb))
    for s, ton in zip(lage.sync_sym, lage.sync_ton):
        rad = P[2 * s:2 * s + Tc]
        tot = np.zeros((Tc, nb))
        for k in range(lage.ntone):
            tot += rad[:, b0 + 2 * k:b0 + 2 * k + nb]
        acc += rad[:, b0 + 2 * ton:b0 + 2 * ton + nb] - tot / lage.ntone
    acc /= len(lage.sync_sym)
    lok = acc == maximum_filter(acc, size=(3, 3), mode="nearest")
    t_i, b_i = np.nonzero(lok & (acc > 1.0))
    ordn = np.argsort(-acc[t_i, b_i])[:max_kand]
    return [(int(t_i[k]), int(b_i[k] + b0), float(acc[t_i[k], b_i[k]])) for k in ordn]


class FonsterAvkodare:
    """Avkodar ett ljudfönster (12 kHz, reellt) där index 0 ligger `fore` s före periodstarten."""

    def __init__(self, lage, hashar, fmin=100.0, fmax=3000.0, max_kand=140, pass_=2, iters=30):
        self.lage = lage
        self.hashar = hashar
        self.fmin, self.fmax = fmin, fmax
        self.max_kand = max_kand
        self.pass_ = pass_
        self.iters = iters

    def _basband(self, X, N, f0):
        """Tonen 0 på f0 Hz → komplext basband med 32 sampel per symbol (frekvensdomän-decimering)."""
        L = self.lage
        M = N // L.dec
        df = FS / N
        k0 = int(round(f0 / df))
        rel = np.arange(-M // 2, M // 2)                     # relativa bin, −fs_d/2 … +fs_d/2
        f_rel = rel * df
        lo, hi = -1.5 * L.spacing, (L.ntone + 0.5) * L.spacing
        w = np.ones(M)
        kant = L.spacing
        w[f_rel < lo - kant] = 0.0
        w[f_rel > hi + kant] = 0.0
        m1 = (f_rel >= lo - kant) & (f_rel < lo)
        w[m1] = 0.5 * (1 + np.cos(np.pi * (lo - f_rel[m1]) / kant))
        m2 = (f_rel > hi) & (f_rel <= hi + kant)
        w[m2] = 0.5 * (1 + np.cos(np.pi * (f_rel[m2] - hi) / kant))
        k = k0 + rel
        ok = (k >= 0) & (k < len(X)) & (w > 0)
        c = np.zeros(M, np.complex128)
        c[rel[ok] % M] = X[k[ok]] * w[ok]
        return np.fft.ifft(c) * (M / N) * 2, f0 - k0 * df   # (basband, kvarvarande frekvensfel Hz)

    def _symboler(self, b, m0, df, fs_d, syms):
        """Komplexa tonvärden (len(syms), ntone) för symbolerna med start m0 (basbandssampel) och
        frekvensfel df. Fasen räknas från periodens tidsaxel, så att symbolerna kan summeras koherent."""
        idx = m0 + 32 * syms[:, None] + np.arange(32)[None, :]
        ok = (idx >= 0) & (idx < len(b))
        v = np.where(ok, b[np.clip(idx, 0, len(b) - 1)], 0)
        v = v * np.exp(-2j * np.pi * df * (idx - m0) / fs_d)
        return np.fft.fft(v, axis=1)[:, :self.lage.ntone]

    def _llr_koherent(self, C, nsym):
        """Bitmetrik som WSJT-X (ft8b, nsym = 2 eller 3): toner i nsym på varandra följande datasymboler
        summeras koherent för alla tonkombinationer, och varje bit får max(|summa|, bit=1) −
        max(|summa|, bit=0). Normeras som WSJT-X normalizebmet och skalas med 2,83."""
        L = self.lage
        inv = np.argsort(np.array(L.gray))                   # ton → bitvärde
        ds = L.data_sym
        # sammanhängande körningar av datasymboler (FT8: 2 × 29, FT4: 3 × 29)
        brott = np.nonzero(np.diff(ds) != 1)[0] + 1
        ut = []
        for kor in np.split(np.arange(len(ds)), brott):
            for g0 in range(0, len(kor), nsym):
                grp = kor[g0:g0 + nsym]
                g = len(grp)
                Cg = C[ds[grp]]                              # (g, ntone)
                summa = np.zeros((L.ntone,) * g, np.complex128)
                for k in range(g):
                    form = [1] * g
                    form[k] = L.ntone
                    summa = summa + Cg[k].reshape(form)
                A = np.abs(summa).ravel()                    # kombinationer, första symbolen mest signifikant
                komb = np.array(np.unravel_index(np.arange(L.ntone ** g), (L.ntone,) * g))   # (g, n)
                for k in range(g):
                    v = inv[komb[k]]
                    for bi in range(L.bits):
                        bit = (v >> (L.bits - 1 - bi)) & 1
                        ut.append(A[bit == 1].max() - A[bit == 0].max())
        llr = np.array(ut)
        sd = llr.std()
        return 2.83 * llr / sd if sd > 0 else llr

    K = 12                                                   # nollutfyllnad: 1/12 tonbredd per bin

    def _finsok(self, b, m_grov, fs_d):
        """Bästa (synkkvot, startsampel, frekvensfel). Effekten per symbol beror inte på symbolens
        fasläge, så ett frekvensfel behöver bara räknas inom symbolen: en nollutfylld FFT (K gånger)
        ger alla frekvenssteg på en gång."""
        L = self.lage
        sync, ton = L.sync_sym, L.sync_ton
        K = self.K
        ns = len(sync)
        ms = m_grov + np.arange(-24, 25)
        idx = ms[:, None, None] + 32 * sync[None, :, None] + np.arange(32)[None, None, :]
        ok = (idx >= 0) & (idx < len(b))
        v = np.where(ok, b[np.clip(idx, 0, len(b) - 1)], 0)
        F = np.fft.fft(v, n=32 * K, axis=2)
        Pw = F.real ** 2 + F.imag ** 2                       # (nm, ns, 32K)
        dks = np.arange(-6, 7)
        tonbin = (np.arange(L.ntone)[:, None] * K + dks[None, :]) % (32 * K)     # (ntone, ndk)
        alla = Pw[:, :, tonbin]                              # (nm, ns, ntone, ndk)
        sig = alla[:, np.arange(ns), ton, :].sum(axis=1)     # (nm, ndk)
        tot = alla.sum(axis=(1, 2)) + 1e-30
        q = sig / tot
        i, j = np.unravel_index(int(np.argmax(q)), q.shape)
        bast = (float(q[i, j]), int(ms[i]), float(dks[j] * L.spacing / K))
        # andra varvet: fint runt bästa (frekvens i kvartssteg, tid ±2 sampel)
        m_c, df_c = bast[1], bast[2]
        ms = m_c + np.arange(-2, 3)
        idx = ms[:, None, None] + 32 * sync[None, :, None] + np.arange(32)[None, None, :]
        ok = (idx >= 0) & (idx < len(b))
        v0 = np.where(ok, b[np.clip(idx, 0, len(b) - 1)], 0)
        j32 = np.arange(32)
        for df in df_c + np.arange(-3, 4) * L.spacing / K / 4:
            F = np.fft.fft(v0 * np.exp(-2j * np.pi * df * j32 / fs_d), axis=2)[:, :, :L.ntone]
            Pw = F.real ** 2 + F.imag ** 2
            q = Pw[:, np.arange(ns), ton].sum(axis=1) / (Pw.sum(axis=(1, 2)) + 1e-30)
            i = int(np.argmax(q))
            if q[i] > bast[0]:
                bast = (float(q[i]), int(ms[i]), float(df))
        return bast

    def _llr(self, S):
        L = self.lage
        D = 10 * np.log10(S[L.data_sym] + 1e-30)            # (ndata, ntone) i dB
        s2 = D[:, np.array(L.gray)]                          # s2[:, v] = effekt för bitvärdet v
        llr = np.zeros((len(D), L.bits))
        v = np.arange(L.ntone)
        for k in range(L.bits):
            bit = (v >> (L.bits - 1 - k)) & 1
            llr[:, k] = s2[:, bit == 1].max(axis=1) - s2[:, bit == 0].max(axis=1)
        llr = llr.ravel()
        var = llr.var()
        if var > 0:
            llr *= math.sqrt(24.0 / var)
        return llr

    def avkoda(self, x, fore):
        """x: ljud (12 kHz). Returnerar lista med Resultat (text, avsändare, …, snr, dt, f_ljud)."""
        L = self.lage
        x = np.asarray(x, np.float64).copy()
        N = len(x) // (L.dec * 32) * (L.dec * 32)
        x = x[:N]
        fs_d = FS / L.dec
        ut, sedda = [], set()
        hop = L.sps // 2
        # start mellan −1,0 och +3,0 s från periodstart (nominellt +0,5 s, alltså DT −1,5 … +2,5 s)
        tmax_frames = int((fore + 3.0) * FS / hop) + 1
        for pas in range(self.pass_):
            X = np.fft.rfft(x)
            kand = _grovsok(x, L, self.fmin, self.fmax, self.max_kand if pas == 0 else self.max_kand // 2,
                            tmax_frames)
            nya = []
            prov_f = []
            for t, bin_, poang in kand:
                f_grov = bin_ * L.spacing / 2
                if any(abs(f_grov - f) < L.spacing and abs(t * hop - n) < L.sps for f, n in prov_f):
                    continue
                b, rest = self._basband(X, N, f_grov)
                q, m0, df = self._finsok(b, t * hop // L.dec, fs_d)
                if q < 1.5 / L.ntone:                        # synken knappt bättre än brus
                    continue
                C = self._symboler(b, m0, df, fs_d, np.arange(L.nsym))
                S = C.real ** 2 + C.imag ** 2
                kod, fel = ldpc_avkoda(self._llr(S), self.iters)
                for nsym in (3, 2):                          # koherenta metriker om den enkla inte räckte
                    # bara för tydlig synk: brus når sällan 2,3 × brusnivån (99:e percentilen 2,1–2,2),
                    # signaler som bara de koherenta metrikerna klarar ligger över 2,36 (syntetiskt prov)
                    if not fel or q * L.ntone < 2.3:
                        break
                    kod, fel = ldpc_avkoda(self._llr_koherent(C, nsym), self.iters)
                if fel:
                    continue
                if not crc_ok(kod[:91]):
                    continue
                a77 = kod[:77].copy()
                if L is FT4:
                    a77 ^= FT4_RVEC
                text, fran, till, loc, typ = unpack(a77, self.hashar)
                f_ljud = f_grov - rest + df
                n_start = m0 * L.dec
                prov_f.append((f_ljud, n_start))
                if text in sedda:
                    continue
                sedda.add(text)
                toner = toner_fran_kod(kod, L)
                Ps = S[np.arange(L.nsym), toner]
                Pn = (S.sum(axis=1) - Ps) / (L.ntone - 1)
                snr_bin = max((Ps.mean() - Pn.mean()) / max(Pn.mean(), 1e-30), 1e-3)
                snr = 10 * math.log10(snr_bin) - 10 * math.log10(2500.0 / L.spacing)
                dt = n_start / FS - fore - 0.5
                r = Resultat(text=text, fran=fran, till=till, loc=loc, typ=typ, lage=L.namn,
                             snr=round(snr), dt=round(dt, 1), f_ljud=round(f_ljud), pas=pas + 1,
                             poang=round(poang, 1))
                ut.append(r)
                nya.append((toner, f_ljud, n_start))
            if not nya or pas + 1 >= self.pass_:
                break
            for toner, f, n0 in nya:
                self._subtrahera(x, toner, f, n0)
        return ut

    def _subtrahera(self, x, toner, f0, n0):
        """Tar bort en avkodad signal ur x (som WSJT-X subtractft8: GFSK-referens, utjämnad komplex
        amplitud A(t) = 2·LP(x·conj(r)), x −= Re(A·r))."""
        L = self.lage
        fas = gfsk_fas(toner, L, f0)
        n = len(fas)
        a, e = max(0, n0), min(len(x), n0 + n)
        if e - a < L.sps:
            return
        r = np.exp(1j * fas[a - n0:e - n0])
        camp = x[a:e] * np.conj(r)
        nf = int(0.33 * FS) if L is FT8 else int(0.12 * FS)
        w = np.sin(np.pi * np.arange(1, nf + 1) / (nf + 1)) ** 2
        w /= w.sum()
        num = oaconvolve(camp, w, mode="same")
        den = oaconvolve(np.ones(len(camp)), w, mode="same")
        A = 2.0 * num / np.maximum(den, 1e-6)
        x[a:e] -= (A * r).real


# ════════════════════════════════════════════════════════════════════
# Strömmande avkodare (används av Signalspanarens motor)
# ════════════════════════════════════════════════════════════════════
class Ft8Avkodare:
    """Tar emot USB-ljud från DSP-tråden, buffrar det med tidsstämplar och avkodar varje FT8-period
    (15 s) eller FT4-period (7,5 s) i en egen tråd. Läget väljs efter uppringningsfrekvensen om
    lage = "AUTO". on_message(dict) anropas från avkodartråden för varje meddelande."""

    BUF_S = 40.0

    def __init__(self, fs_in, on_message):
        self.fs_in = int(fs_in)
        self.D = self.fs_in // FS
        self.on_message = on_message
        self.lage = "AUTO"
        self.enabled = False
        self.hashar = Hashar()
        self.h = firwin(95, 4500.0, fs=self.fs_in)
        self.zi = np.zeros(len(self.h) - 1)
        self.fas = 0
        self.lock = threading.Lock()
        self.buf = np.zeros(int(self.BUF_S * FS), np.float32)
        self.n_tot = 0                     # antal sampel (12 kHz) som skrivits sedan start
        self.t0 = None                     # tid för sampel 0
        self.dial = None
        self.gjorda = set()
        self.senast = {"perioder": 0, "meddelanden": 0, "tid_s": 0.0, "lage": "", "dial": 0.0}
        self.running = True
        self.thread = threading.Thread(target=self._run, name="FT8", daemon=True)
        self.thread.start()

    def stop(self):
        self.running = False

    def reset(self):
        with self.lock:
            self.n_tot = 0
            self.t0 = None
            self.zi[:] = 0
            self.fas = 0

    def feed(self, a, t_slut, dial):
        """a: ljud (fs_in) för blocket som slutar vid tiden t_slut (time.time()), dial: inställd frekvens."""
        if not self.enabled:
            return
        if self.dial is None or abs(dial - self.dial) > 1.0:
            self.reset()
            self.dial = dial
        y, self.zi = lfilter(self.h, 1.0, np.asarray(a, np.float64), zi=self.zi)
        y = y[self.fas::self.D]
        self.fas = (self.fas - len(a)) % self.D
        n = len(y)
        with self.lock:
            t_start = t_slut - n / FS
            if self.t0 is None:
                self.t0 = t_start - self.n_tot / FS
            else:
                forvant = self.t0 + self.n_tot / FS
                if abs(t_start - forvant) > 0.5:             # glapp eller stopp i källan: börja om
                    self.n_tot = 0
                    self.t0 = t_start
                elif abs(t_start - forvant) > 0.02:          # långsam drift (klockor): följ mjukt
                    self.t0 += 0.05 * (t_start - forvant)
            L = len(self.buf)
            i = self.n_tot % L
            if i + n <= L:
                self.buf[i:i + n] = y
            else:
                k = L - i
                self.buf[i:] = y[:k]
                self.buf[:n - k] = y[k:]
            self.n_tot += n

    def _utsnitt(self, t_fran, t_till):
        with self.lock:
            if self.t0 is None:
                return None
            i0 = int(round((t_fran - self.t0) * FS))
            i1 = int(round((t_till - self.t0) * FS))
            L = len(self.buf)
            if i0 < max(0, self.n_tot - L) or i1 > self.n_tot:
                return None
            idx = np.arange(i0, i1) % L
            return self.buf[idx].astype(np.float64)

    def _run(self):
        while self.running:
            time.sleep(0.25)
            if not self.enabled or self.dial is None:
                continue
            dial = self.dial
            L = valj_lage(dial) if self.lage == "AUTO" else LAGEN.get(self.lage, FT8)
            fore, efter = L.fonster
            nu = time.time()
            with self.lock:
                senaste = self.t0 + self.n_tot / FS if self.t0 is not None else 0.0
            # senaste hela perioden vars fönster täcks av bufferten
            ps = math.floor((senaste - efter) / L.period) * L.period
            nyckel = (L.namn, round(ps, 1), round(dial))
            if ps + efter > senaste or nyckel in self.gjorda or nu - ps > 60:
                continue
            x = self._utsnitt(ps - fore, ps + efter)
            self.gjorda.add(nyckel)
            if len(self.gjorda) > 200:
                self.gjorda = set(sorted(self.gjorda, key=lambda k: k[1])[-100:])
            if x is None:
                continue
            t_a = time.perf_counter()
            try:
                res = FonsterAvkodare(L, self.hashar).avkoda(x, fore)
            except Exception:
                log.exception("%s-avkodningen misslyckades", L.namn)
                continue
            tid = time.perf_counter() - t_a
            self.senast = {"perioder": self.senast["perioder"] + 1,
                           "meddelanden": self.senast["meddelanden"] + len(res),
                           "tid_s": tid, "lage": L.namn, "dial": dial, "senaste_antal": len(res)}
            log.info("%s %.4f MHz period %s: %d meddelanden (%.1f s)", L.namn, dial / 1e6,
                     time.strftime("%H:%M:%S", time.gmtime(ps)), len(res), tid)
            for r in sorted(res, key=lambda r: r["f_ljud"]):
                self.on_message(self._som_meddelande(r, dial, ps))

    @staticmethod
    def _som_meddelande(r, dial, ps):
        text = r["text"]
        if text.startswith("CQ"):
            kind = "CQ"
        elif r["typ"] == "0.0":
            kind = "fritext"
        elif r["loc"] in ("RR73", "RRR", "73"):
            kind = "kvittens"
        elif lokator_till_pos(r["loc"]):
            kind = "lokator"
        elif r["loc"]:
            kind = "rapport"
        else:
            kind = {"4": "anrop", "0.1": "DXpedition", "0.3": "Field Day", "0.4": "Field Day", "0.5": "telemetri",
                    "3": "RTTY Roundup", "5": "EU VHF"}.get(r["typ"], "typ " + r["typ"])
        pos = lokator_till_pos(r["loc"]) if kind in ("CQ", "lokator") else None
        return {"type": r["lage"], "time": ps, "freq": dial + r["f_ljud"], "level": r["snr"],
                "src": r["fran"].strip("<>"), "name": r["till"], "kind": kind, "pos": pos, "text": text,
                "details": [("Meddelande", text), ("SNR (2500 Hz)", f"{r['snr']:+d} dB"),
                            ("DT", f"{r['dt']:+.1f} s"), ("Ljudfrekvens", f"{r['f_ljud']} Hz"),
                            ("Uppringning", f"{dial / 1e6:.4f} MHz"), ("Meddelandetyp", r["typ"]),
                            ("Pass", str(r["pas"]))]}


def selftest():
    """Syntetisk FT8- och FT4-period med två signaler i brus (−12 och −16 dB) samt packning."""
    rng = np.random.default_rng(7)
    ok = True
    for lage, snr2 in ((FT8, -16), (FT4, -12)):
        fore, efter = lage.fonster
        n = int(round((fore + efter) * FS))
        x = rng.normal(0, 1.0, n)
        pn = 2500 / (FS / 2)
        for c2, f0, dt, snr in (("SM5ABC", 1000.0, 0.2, -10), ("OH6AI", 1600.0, -0.3, snr2)):
            s = syntes(pack_std("CQ", c2, "JO89"), lage, f0)
            n0 = int(round((fore + 0.5 + dt) * FS))
            x[n0:n0 + len(s)] += math.sqrt(2 * pn * 10 ** (snr / 10)) * s
        t0 = time.perf_counter()
        res = FonsterAvkodare(lage, Hashar()).avkoda(x, fore)
        texter = sorted(r["text"] for r in res)
        bra = texter == ["CQ OH6AI JO89", "CQ SM5ABC JO89"]
        ok &= bra
        print(f"  {lage.namn}-avkodare: {'OK' if bra else 'FEL'} ({', '.join(texter) or 'inget'}, "
              f"{time.perf_counter() - t0:.1f} s)")
    return ok
