#include "EventLog.h"

extern "C" {
#include "usbd_cdc.h"
#include "usbd_ep_conf.h"
#include "usbd_msc.h"
#include "usbd_msc_scsi.h"
}

namespace {

constexpr uint8_t StorageInterface = 2;
constexpr uint16_t PacketSize = 64;
constexpr uint16_t PmaStart = 6 * 8; // Endpoint descriptors 0 through 5
constexpr uint16_t PmaEnd = PmaStart + 6 * PacketSize + CDC_CMD_PACKET_SIZE;
static_assert(PmaEnd <= 512, "USB buffers must fit the STM32F103 PMA");
static_assert(MSC_MEDIA_PACKET == EventLog::UsbSectorSize, "Bound interrupt reads to one sector");

void *mscData = nullptr;
alignas(4) uint8_t configuration[128];

int8_t storageInit(uint8_t)
{
    return 0;
}

int8_t capacity(uint8_t lun, uint32_t *count, uint16_t *size)
{
    if (lun != 0 || !EventLog::usbReady()) {
        return -1;
    }
    *count = EventLog::UsbSectorCount;
    *size = EventLog::UsbSectorSize;
    return 0;
}

int8_t ready(uint8_t lun)
{
    return lun == 0 && EventLog::usbReady() ? 0 : -1;
}

int8_t writeProtected(uint8_t)
{
    return 1;
}

int8_t readSectors(uint8_t lun, uint8_t *buffer, uint32_t sector, uint16_t count)
{
    return lun == 0 && EventLog::usbRead(sector, count, buffer) ? 0 : -1;
}

int8_t writeSectors(uint8_t, uint8_t *, uint32_t, uint16_t)
{
    return -1;
}

int8_t maxLun()
{
    return 0;
}

int8_t inquiry[] = {
    0, static_cast<int8_t>(0x80), 2, 2, 31, 0, 0, 0,
    'D','a','V','i','n','c','i',' ',
    'E','v','e','n','t',' ','L','o','g','s',' ',' ',' ',' ',' ',' ',
    '0','0','0','1'
};
USBD_StorageTypeDef storage = {
    storageInit, capacity, ready, writeProtected, readSectors, writeSectors, maxLun, inquiry
};

// The core tracks one class. Present the ST MSC driver with its own state
// while it runs and restore the CDC state before returning to the core.
class MscContext {
public:
    explicit MscContext(USBD_HandleTypeDef *device)
        : dev(device), cdcData(device->pClassData),
          cdcClassData(device->pClassDataCmsit[0]), cdcUser(device->pUserData[0])
    {
        dev->pClassData = mscData;
        dev->pClassDataCmsit[0] = mscData;
        dev->pUserData[0] = &storage;
    }

    ~MscContext()
    {
        mscData = dev->pClassDataCmsit[0];
        dev->pClassData = cdcData;
        dev->pClassDataCmsit[0] = cdcClassData;
        dev->pUserData[0] = cdcUser;
    }

private:
    USBD_HandleTypeDef *dev;
    void *cdcData;
    void *cdcClassData;
    void *cdcUser;
};

uint8_t init(USBD_HandleTypeDef *dev, uint8_t index)
{
    const uint8_t result = USBD_CDC.Init(dev, index);
    if (result != USBD_OK) {
        return result;
    }
    uint8_t mscResult;
    {
        MscContext context(dev);
        mscResult = USBD_MSC.Init(dev, index);
    }
    if (mscResult != USBD_OK) {
        USBD_CDC.DeInit(dev, index);
    } else {
        EventLog::usbLoad();
    }
    return mscResult;
}

uint8_t deinit(USBD_HandleTypeDef *dev, uint8_t index)
{
    if (mscData) {
        MscContext context(dev);
        USBD_MSC.DeInit(dev, index);
    }
    return USBD_CDC.DeInit(dev, index);
}

uint8_t setup(USBD_HandleTypeDef *dev, USBD_SetupReqTypedef *request)
{
    const uint8_t recipient = request->bmRequest & USB_REQ_RECIPIENT_MASK;
    const uint8_t index = static_cast<uint8_t>(request->wIndex);
    if ((recipient == USB_REQ_RECIPIENT_INTERFACE && index == StorageInterface) ||
        (recipient == USB_REQ_RECIPIENT_ENDPOINT &&
         (index == MSC_EPIN_ADDR || index == MSC_EPOUT_ADDR))) {
        MscContext context(dev);
        return USBD_MSC.Setup(dev, request);
    }
    return USBD_CDC.Setup(dev, request);
}

uint8_t dataIn(USBD_HandleTypeDef *dev, uint8_t endpoint)
{
    if (endpoint == (MSC_EPIN_ADDR & 0x0f)) {
        MscContext context(dev);
        return USBD_MSC.DataIn(dev, endpoint);
    }
    return USBD_CDC.DataIn(dev, endpoint);
}

uint8_t dataOut(USBD_HandleTypeDef *dev, uint8_t endpoint)
{
    if (endpoint == MSC_EPOUT_ADDR) {
        MscContext context(dev);
        return USBD_MSC.DataOut(dev, endpoint);
    }
    return USBD_CDC.DataOut(dev, endpoint);
}

uint8_t *descriptor(uint16_t *length)
{
    *length = configuration[2];
    return configuration;
}

bool buildDescriptor()
{
    constexpr uint8_t ConfigHeaderSize = 9;
    // Associate CDC interfaces 0 and 1, leaving interface 2 for MSC/BOT.
    const uint8_t cdcAssociation[] = {8, 0x0b, 0, 2, 2, 2, 0, 0};
    const uint8_t mscInterface[] = {
        9, 4, StorageInterface, 0, 2, 8, 6, 0x50, 0,
        7, 5, MSC_EPOUT_ADDR, 2, PacketSize, 0, 0,
        7, 5, MSC_EPIN_ADDR, 2, PacketSize, 0, 0
    };
    uint16_t cdcLength;
    const uint8_t *cdc = USBD_CDC.GetFSConfigDescriptor(&cdcLength);
    const size_t length = cdcLength + sizeof cdcAssociation + sizeof mscInterface;
    if (!cdc || cdcLength < ConfigHeaderSize || length > sizeof configuration) {
        return false;
    }
    memcpy(configuration, cdc, ConfigHeaderSize);
    memcpy(configuration + ConfigHeaderSize, cdcAssociation, sizeof cdcAssociation);
    memcpy(configuration + ConfigHeaderSize + sizeof cdcAssociation,
           cdc + ConfigHeaderSize, cdcLength - ConfigHeaderSize);
    memcpy(configuration + cdcLength + sizeof cdcAssociation, mscInterface, sizeof mscInterface);
    configuration[2] = static_cast<uint8_t>(length);
    configuration[4] = 3;
    return true;
}

USBD_ClassTypeDef composite;

}

extern "C" {

extern uint8_t USBD_Class_DeviceDesc[];
USBD_StatusTypeDef __real_USBD_LL_Init(USBD_HandleTypeDef *dev);
USBD_StatusTypeDef __real_USBD_RegisterClass(USBD_HandleTypeDef *dev, USBD_ClassTypeDef *driver);
int8_t __real_SCSI_ProcessCmd(USBD_HandleTypeDef *dev, uint8_t lun, uint8_t *command);

USBD_StatusTypeDef __wrap_USBD_LL_Init(USBD_HandleTypeDef *dev)
{
    const auto result = __real_USBD_LL_Init(dev);
    if (result != USBD_OK) {
        return result;
    }
    auto *pcd = static_cast<PCD_HandleTypeDef *>(dev->pData);
    pcd->Init.dev_endpoints = 6;
    HAL_PCDEx_PMAConfig(pcd, 0x00, PCD_SNG_BUF, PmaStart);
    HAL_PCDEx_PMAConfig(pcd, 0x80, PCD_SNG_BUF, PmaStart + PacketSize);
    HAL_PCDEx_PMAConfig(pcd, CDC_OUT_EP, PCD_SNG_BUF, PmaStart + 2 * PacketSize);
    HAL_PCDEx_PMAConfig(pcd, CDC_IN_EP, PCD_SNG_BUF, PmaStart + 3 * PacketSize);
    HAL_PCDEx_PMAConfig(pcd, CDC_CMD_EP, PCD_SNG_BUF, PmaStart + 4 * PacketSize);
    HAL_PCDEx_PMAConfig(pcd, MSC_EPOUT_ADDR, PCD_SNG_BUF,
                       PmaStart + 4 * PacketSize + CDC_CMD_PACKET_SIZE);
    HAL_PCDEx_PMAConfig(pcd, MSC_EPIN_ADDR, PCD_SNG_BUF,
                       PmaStart + 5 * PacketSize + CDC_CMD_PACKET_SIZE);
    return result;
}

USBD_StatusTypeDef __wrap_USBD_RegisterClass(USBD_HandleTypeDef *dev, USBD_ClassTypeDef *driver)
{
    if (driver != &USBD_CDC || !buildDescriptor()) {
        return __real_USBD_RegisterClass(dev, driver);
    }
    // USB IAD composite device class tuple.
    USBD_Class_DeviceDesc[4] = 0xef;
    USBD_Class_DeviceDesc[5] = 0x02;
    USBD_Class_DeviceDesc[6] = 0x01;
    composite = USBD_CDC;
    composite.Init = init;
    composite.DeInit = deinit;
    composite.Setup = setup;
    composite.DataIn = dataIn;
    composite.DataOut = dataOut;
    composite.GetFSConfigDescriptor = descriptor;
    return __real_USBD_RegisterClass(dev, &composite);
}

int8_t __wrap_SCSI_ProcessCmd(USBD_HandleTypeDef *dev, uint8_t lun, uint8_t *command)
{
    const int8_t result = __real_SCSI_ProcessCmd(dev, lun, command);
    if (result == 0 && lun == 0 && command[0] == SCSI_START_STOP_UNIT) {
        if ((command[4] & 3) == 2) {
            EventLog::usbEject();
        } else if (command[4] & 1) {
            EventLog::usbLoad();
        }
    }
    return result;
}

}
