"""The faster CPU text detector must give the same output as the original (needs PyTorch)."""
import pytest

torch = pytest.importorskip("torch")
pytest.importorskip("torch.fx.experimental.optimization")

from models import _faster_cpu_detector  # noqa: E402


class TinyCraft(torch.nn.Module):
    """Conv + BatchNorm blocks returning a tuple, like EasyOCR's CRAFT."""

    def __init__(self):
        super().__init__()
        self.body = torch.nn.Sequential(
            torch.nn.Conv2d(3, 8, 3, padding=1), torch.nn.BatchNorm2d(8), torch.nn.ReLU(),
            torch.nn.Conv2d(8, 4, 3, padding=1), torch.nn.BatchNorm2d(4), torch.nn.ReLU())
        self.head = torch.nn.Conv2d(4, 2, 1)

    def forward(self, x):
        feature = self.body(x)
        return self.head(feature).permute(0, 2, 3, 1), feature


def test_faster_detector_matches_original():
    torch.manual_seed(0)
    net = TinyCraft()
    for bn in (net.body[1], net.body[4]):  # non-trivial running statistics
        bn.running_mean.uniform_(-1, 1)
        bn.running_var.uniform_(0.5, 2)
    net.eval()
    fast = _faster_cpu_detector(torch.nn.DataParallel(net))
    assert fast is not net
    for shape in ((1, 3, 40, 64), (1, 3, 57, 33)):  # any image size
        x = torch.rand(shape)
        with torch.no_grad():
            for want, got in zip(net(x), fast(x)):
                assert torch.allclose(want, got, atol=1e-5)


def test_faster_detector_falls_back_on_failure():
    class Odd:  # not a torch module: can't be rearranged
        pass

    odd = Odd()
    assert _faster_cpu_detector(odd) is odd
