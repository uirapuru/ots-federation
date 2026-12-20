import java.nio.file.*;
import java.util.*;

import org.dom4j.*;

import com.atakmap.Tak.GeoEvent;
import com.google.protobuf.TextFormat;

import tak.server.cot.CotEventContainer;
import tak.server.federation.ProtoBufHelper;

/**
 * Dla kazdej probki CoT zapisuje GeoEvent z cot2protoBuf (format tekstowy)
 * i zdarzenie odtworzone przez proto2cot.
 *
 * explicitBrokeringCallsign/Uid TAK Server ustawia z <marti><dest> przed
 * zamiana - tu robimy to samo recznie.
 */
public class Golden {
    public static void main(String[] args) throws Exception {
        Path in = Paths.get(args[0]);
        Path out = Paths.get(args[1]);
        List<Path> files = new ArrayList<>();
        try (DirectoryStream<Path> stream = Files.newDirectoryStream(in, "*.xml")) {
            stream.forEach(files::add);
        }
        Collections.sort(files);
        for (Path file : files) {
            Document doc = DocumentHelper.parseText(Files.readString(file));
            CotEventContainer cot = new CotEventContainer(doc);
            List<String> callsigns = new ArrayList<>();
            List<String> uids = new ArrayList<>();
            for (Object node : doc.selectNodes("/event/detail/marti/dest")) {
                Element dest = (Element) node;
                if (dest.attributeValue("callsign") != null) callsigns.add(dest.attributeValue("callsign"));
                if (dest.attributeValue("uid") != null) uids.add(dest.attributeValue("uid"));
            }
            if (!callsigns.isEmpty()) cot.setContextValue("explicitBrokeringCallsign", callsigns);
            if (!uids.isEmpty()) cot.setContextValue("explicitBrokeringUid", uids);
            GeoEvent geo = ProtoBufHelper.getInstance().cot2protoBuf(cot);
            String base = file.getFileName().toString().replaceAll("\\.xml$", "");
            Files.writeString(out.resolve(base + ".pb.txt"), TextFormat.printer().printToString(geo));
            Files.writeString(out.resolve(base + ".back.xml"),
                    ProtoBufHelper.getInstance().proto2cot(geo).asXml());
        }
    }
}
