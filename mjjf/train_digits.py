"""用合成笔迹训练计分格模型。训练依赖 torch 和 onnx，运行 DEMO 不需要这两个包。"""

import argparse
import random
from pathlib import Path

import cv2
import numpy as np
import torch
from torch import nn


# 每对数字表示一处落笔坐标，空格分隔需要提笔的笔画。
STROKES = {
    '0': ['4081929698481806012040', '518191969858281602204162', '2070929759381705023072'],
    '1': ['5059', '325059', '215069 2999', '20505939', '6059', '4149', '706429', '4071843919'],
    '2': ['031150819385390999', '11608183482999', '006092930999', '02217081944619087999',
          '20608275482979', '306065180888', '205056190979'],
    '3': ['02206091744476975929', '117091447594975929', '10607153448597592908', '1060814496975929'],
    '4': ['3013143594 6069', '1003359474 7169', '820696 7079', '3004246583 5259',
          '3002143594 7169', '2004367694 725459', '201416388696 7269'],
    '5': ['900004548597693908', '901004248496794918', '901023134486884919', '9020046486985908',
          '901003256739', '902014386839', '901004265859', '40242919 2493', '50352809 3392'],
    '6': ['7020140729689785542405', '8030151638699785541515', '905426193987654516', '804425293968864507'],
    '7': ['00904839', '109079', '029159 2595', '009069', '10909499', '00718349', '1062826539'],
    '8': ['5011022466959749180625816050', '9040132467976928180534918050', '50101244869859080615719150'],
    '9': ['957141130425759291906010035595 9089', '8541130335669291602112123594 9079',
          '912004157592605098', '812103055594926010 9189'],
    '+': ['0595 5059', '0694 6059', '0594 5159', '0595 6259'],
    '-': ['0595', '0594', '0695', '0495', '054395'],
}


def templates():
    return {char: [[np.array(list(stroke), np.float32).reshape(-1, 2) / 9
                    for stroke in path.split()] for path in variants]
            for char, variants in STROKES.items()}


def render(shapes, printed=False):
    # 随机组合正负号和一至三位数字，混入无符号读数、笔画相交和上下缺笔。
    uniform = random.uniform
    length = random.choices((1, 2, 3), (.53, .40, .07))[0]
    digits = str(random.randrange(0 if length == 1 else 10**(length-1), 10**length))
    if length == 2 and random.random() < .4:
        digits = '1' + digits[1]
    sign = '' if digits == '0' else random.choice(('-', '-', '-', '+', '+', '+', '', ''))
    canvas = np.zeros((66, 240), np.uint8)
    x = 14
    thick = uniform(1.6, 4.6)
    slant = uniform(-.25, .28)
    ratio = uniform(.55, 1.0)
    for char in sign + digits:
        h = uniform(29, 43)
        w = h * ratio * uniform(.7, 1.2)
        if char == '1':
            w *= uniform(.28, .69)
        if char in '+-':
            w = uniform(19, 40)
            h *= uniform(.63, 1.02)
        y = 33 - h / 2 + uniform(-5, 5)
        shape = random.choice(shapes[char])
        for stroke in shape:
            points = stroke + np.random.normal(0, .042, stroke.shape)
            points[:, 0] = x + points[:, 0] * w - (points[:, 1] - .5) * h * slant
            points[:, 1] = y + points[:, 1] * h
            cv2.polylines(canvas, [np.rint(points).astype(np.int32)], False, 255,
                          max(1, round(thick * uniform(.73, 1.15))), cv2.LINE_AA)
        x += w + uniform(-3, 14)
    if printed:
        canvas.fill(0)
        font = random.choice((cv2.FONT_HERSHEY_SIMPLEX, cv2.FONT_HERSHEY_DUPLEX, cv2.FONT_HERSHEY_PLAIN))
        scale = uniform(1.8, 3.2) if font == cv2.FONT_HERSHEY_PLAIN else uniform(.88, 1.55)
        cv2.putText(canvas, sign + digits, (10, 51), font, scale, random.randint(165, 255),
                    random.choice((1, 2, 2, 3)), cv2.LINE_AA)
        canvas = cv2.warpAffine(canvas, np.float32([[1, slant*.6, 2], [0, 1, 0]]), (240, 66))
    elif random.random() < .55:
        canvas[:random.randint(7, 21)] = 0
        canvas[random.randint(45, 61):] = 0
    if random.random() < .55:
        canvas = cv2.GaussianBlur(canvas, (5, 5), uniform(.5, 1.45))
        canvas = cv2.threshold(canvas, canvas.max() * uniform(.28, .55), 255, cv2.THRESH_BINARY)[1]
    x, y, w, h = cv2.boundingRect(canvas)
    scale = min(uniform(16, 23) / h, uniform(50, 62) / w)
    w2, h2 = max(1, round(w * scale)), max(1, round(h * scale))
    out = np.zeros((24, 64), np.uint8)
    x2 = (64 - w2 + random.randint(-2, 2)) // 2
    y2 = (24 - h2 + random.randint(-1, 1)) // 2
    out[y2:y2+h2, x2:x2+w2] = cv2.resize(canvas[y:y+h, x:x+w], (w2, h2), interpolation=cv2.INTER_AREA)
    if random.random() < .32:
        out = cv2.GaussianBlur(out, (3, 3), .65)
    return out, ['-+ '.index(sign or ' '), *map(int, digits), *([10] * (3 - length))]


def augment(samples):
    # 实拍样本按单格独立抽取，训练数据不含位置、整表或姓名。
    ink, value = random.choice(samples)
    h, w = ink.shape
    u = random.uniform
    scale = min(u(18, 24) / h, u(48, 61) / w)
    matrix = cv2.getRotationMatrix2D((w/2, h/2), u(-8, 8), scale)
    matrix[0, 0] *= u(.85, 1.13)
    matrix[0, 1] += u(-.12, .12) * scale
    matrix[:, 2] = [32+u(-1.2, 1.2), 12+u(-1.3, 1.3)] - matrix[:, :2] @ [w/2, h/2]
    # 手机缩图和灰底会让同一笔画变粗、断开，或在格线上下被截断。
    if random.random() < .45:
        kernel = np.ones((2, 2), np.uint8)
        ink = random.choice((cv2.erode, cv2.dilate))(ink, kernel)
    if h >= 25 and random.random() < .35:
        ink = ink.copy()
        ink[:random.randint(0, 3)] = 0
        ink[h-random.randint(0, 3):] = 0
    image = cv2.warpAffine(ink, matrix, (64, 24))
    if random.random() < .5:
        image = cv2.GaussianBlur(image, (3, 3), .66)
    digits = str(abs(value))
    return image, [0 if value < 0 else 1 if value else 2, *map(int, digits), *([10] * (3 - len(digits)))]


def train(sample_dir=None):
    random.seed(208)
    np.random.seed(208)
    torch.manual_seed(208)
    torch.set_num_threads(min(torch.get_num_threads(), 6))
    device = 'cuda' if torch.cuda.is_available() else 'cpu'
    shapes = templates()
    print('开始生成训练笔迹', device, flush=True)
    samples = []
    if sample_dir:
        for path in sorted(sample_dir.glob('*/*.png')):
            value = int(path.parent.name)
            if abs(value) > 999:
                raise ValueError('样本需为一至三位整数')
            samples.append((cv2.imdecode(np.frombuffer(path.read_bytes(), np.uint8), 0), value))
    print('实拍样本数', len(samples), flush=True)
    inputs, labels = zip(*(render(shapes) for _ in range(32000)))
    extra, targets = zip(*(render(shapes, printed=True) for _ in range(12000)))
    inputs, labels = extra + inputs, targets + labels
    if samples:
        real, target = zip(*(augment(samples) for _ in range(16000)))
        inputs, labels = real + inputs, target + labels
    inputs = torch.tensor(np.array(inputs), device=device).float().unsqueeze(1) / 255
    labels = torch.tensor(labels, device=device)
    model = nn.Sequential(
        nn.Conv2d(1, 16, 3, padding=1), nn.BatchNorm2d(16), nn.ReLU(), nn.MaxPool2d(2),
        nn.Conv2d(16, 32, 3, padding=1), nn.BatchNorm2d(32), nn.ReLU(), nn.MaxPool2d(2),
        nn.Conv2d(32, 48, 3, padding=1), nn.BatchNorm2d(48), nn.ReLU(), nn.MaxPool2d(2),
        nn.Flatten(), nn.Linear(48 * 3 * 8, 160), nn.ReLU(), nn.Dropout(.16), nn.Linear(160, 36),
    ).to(device, memory_format=torch.channels_last)
    optimizer = torch.optim.AdamW(model.parameters(), lr=.003)
    schedule = torch.optim.lr_scheduler.CosineAnnealingLR(optimizer, T_max=15)
    for epoch in range(15):
        model.train()
        for batch in torch.randperm(len(inputs)-1000, device=device).split(256):
            scores = model(inputs[batch]).split((3, 11, 11, 11), 1)
            loss = sum(nn.functional.cross_entropy(pred, labels[batch, i]) for i, pred in enumerate(scores))
            optimizer.zero_grad(set_to_none=True)
            loss.backward()
            optimizer.step()
        schedule.step()
        model.eval()
        with torch.no_grad():
            scores = model(inputs[-1000:]).split((3, 11, 11, 11), 1)
            pred = torch.stack([p.argmax(1) for p in scores], dim=1)
            print(epoch + 1, '合成验证集整格正确率', (pred == labels[-1000:]).all(1).float().mean().item(), flush=True)
    model.cpu().eval()
    target = Path(__file__).parent / 'models' / 'score_digits.onnx'
    target.parent.mkdir(exist_ok=True)
    torch.onnx.export(model, torch.zeros(1, 1, 24, 64), str(target),
                      input_names=['ink'], output_names=['scores'], opset_version=17,
                      dynamic_axes={'ink': {0: 'cells'}, 'scores': {0: 'cells'}})


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--samples', type=Path, help='可选的黑底白字单格 PNG 目录，子目录名为分数')
    train(parser.parse_args().samples)
